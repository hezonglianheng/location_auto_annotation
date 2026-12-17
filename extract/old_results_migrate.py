# encoding: utf8
"""把旧 extract 主文件（schema 2.x）一次性迁移到 v3 主文件。

本脚本只做落盘结构转换，不调用句法分析、词网或模型；业务代码不得导入它。
旧记录中无法精确定位的证据不会写入主文件，而是写入 ``<OUTPUT>.migration.jsonl``。

用法::

    python -m extract.old_results_migrate INPUT OUTPUT --source-root .
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Iterable, Iterator

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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


def _candidate_from_entry(
    entry: dict,
    token_index: int,
    tokens: list[str],
    token_spans: list[list[int]],
    attempts: list[dict],
    row_screening: dict,
    line_no: int,
    index: int,
) -> tuple[dict, list[str]]:
    word = tokens[token_index]
    grounding = [item for _, item in entry["grounding"]]
    missing: list[str] = []
    if not grounding:
        missing.append("missing_grounding")

    # 同一词位只能采用一份结构解；不同解必须逐项一致，不能把角色拼在一起。
    selected: list[dict] = []
    for item in grounding:
        if item.get("keep") is False or item.get("status") in NEGATIVE_CANDIDATE_STATUSES:
            continue
        selected.append(item)
    pool = selected or grounding
    signatures = {
        (
            item.get("selected_rule"),
            item.get("selected_variant"),
            tuple(
                (role, (item.get(alias) or {}).get("word") if isinstance(item.get(alias), dict) else None)
                for role, aliases in ROLE_ALIASES.items()
                for alias in aliases[:1]
            ),
        )
        for item in pool
    }
    if len(signatures) > 1:
        raise _error(line_no, f"词位 {token_index}:{word} 存在多套冲突的角色解，不能安全迁移")
    source_item = pool[0] if pool else {}
    if isinstance(source_item.get("word"), str) and source_item["word"] != word:
        raise _error(line_no, f"词位 {token_index}:{word} 的 grounding word 与分词不一致")
    roles = {role: _role_from_item(source_item, role) for role in ROLE_NAMES}
    rule = _rule_from_item(source_item)
    requirements = rule.get("requirement") if isinstance(rule.get("requirement"), dict) else {}
    required_missing = [
        role for role, required in requirements.items() if required is True and roles.get(role) is None
    ]
    if required_missing:
        missing.append("missing_required_roles:" + ",".join(sorted(required_missing)))
    has_roles = any(value is not None for value in roles.values()) and not required_missing
    if has_roles and not (isinstance(rule.get("name"), str) and rule.get("name")):
        has_roles = False
        missing.append("missing_rule_name")
    if not has_roles:
        missing.append("missing_roles")

    candidate_ids = {candidate_id for item in grounding if (candidate_id := _candidate_id(item))}
    matched_attempts = [
        dict(item) for item in attempts if _candidate_id(item) in candidate_ids
    ]
    check_attempts = [
        item
        for item in matched_attempts
        if isinstance(item.get("role_checks"), dict) and item["role_checks"]
    ]
    ambiguous_checks = False
    if len(check_attempts) > 1:
        # 同 ID 的多份检查不能混用：词位、检查字段与 attempt 级判定必须完全一致；
        # 任何影响准入的差异（如 ok 相反或角色位置不同）都按歧义处理，不能取最后一份。
        signatures = {
            json.dumps(
                {
                    "role_checks": item.get("role_checks"),
                    "status": item.get("status"),
                    "ok": item.get("ok"),
                    "reason": item.get("reason"),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            for item in check_attempts
        }
        if len(signatures) > 1:
            missing.append("ambiguous_role_checks")
            ambiguous_checks = True
    if ambiguous_checks:
        attempt = {}
        checks = {}
        lexeme = {"status": "skip"}
    else:
        attempt = check_attempts[-1] if check_attempts else {}
        checks = {
            role: dict(value)
            for role, value in (attempt.get("role_checks") or {}).items()
            if isinstance(value, dict)
        } if isinstance(attempt.get("role_checks"), dict) else {}
        mismatched = [
            role
            for role, value in checks.items()
            if role in ROLE_NAMES
            and isinstance(roles.get(role), dict)
            and isinstance(value.get("word"), str)
            and roles[role].get("word")
            and value["word"] != roles[role]["word"]
        ]
        if mismatched:
            missing.append("role_check_mismatch:" + ",".join(sorted(mismatched)))
            checks = {}
        if has_roles and checks:
            status = _lexeme_status(grounding, attempt, checks)
            lexeme = {"status": status, "records": checks}
            if status == "skip":
                missing.append("missing_role_checks")
        else:
            lexeme = {"status": "skip"}
            if has_roles:
                missing.append("missing_role_checks")

    if has_roles:
        role_extract = {
            "status": "pass",
            "tools": entry["tools"],
            "roles": roles,
            "rule": rule,
        }
    elif grounding:
        role_extract = {
            "status": "fail",
            "tools": entry["tools"],
            "roles": roles,
            "rule": rule,
        }
    else:
        role_extract = {
            "status": "skip",
            "tools": entry["tools"],
            "roles": {},
            "rule": rule,
        }

    verdict = entry["verdicts"][0][1] if entry["verdicts"] else None
    row_source = row_screening.get("source")
    screening = _screening_from_verdict(verdict, row_source)
    if verdict is None:
        missing.append("missing_verdict")

    explicit_no_llm = verdict is None and row_source in {"no_llm", "unfilled_prompt"}
    if explicit_no_llm:
        # 旧记录明确未启用 LLM：no_llm 是真实状态，不算缺失。
        screening["extractable_reason"] = records.extractable_reason(row_screening)
        incomplete = not (
            role_extract["status"] == "pass" and lexeme["status"] == "pass"
        )
    else:
        incomplete = not (
            role_extract["status"] == "pass"
            and lexeme["status"] == "pass"
            and screening["status"] != "error"
        )
    # 阶段状态可能仍是 pass，但证据缺失/歧义（如同 candidate_id 的 role_checks
    # 冲突）不能被当成完整迁移；只有显式 no_llm 的 missing_verdict 不算缺失。
    if any(
        not (explicit_no_llm and reason == "missing_verdict") for reason in missing
    ):
        incomplete = True
    candidate: dict[str, Any] = {
        "index": index,
        "word": word,
        "token_index": token_index,
        "span": list(token_spans[token_index]),
        "role_extract": role_extract,
        "lexeme_check": lexeme,
        "screening": screening,
        "attempts": matched_attempts,
    }
    if incomplete:
        candidate["migration"] = {
            "incomplete": True,
            "missing": sorted(set(missing)),
        }
    return candidate, missing


def _build_record(
    record: dict,
    source_root: Path,
    line_no: int,
    already_v3: bool,
    default_backend: str = "unknown",
) -> tuple[dict, dict[str, Any]]:
    if already_v3:
        try:
            records.validate_record(record)
        except ValueError as exc:
            raise _error(line_no, f"已是 v3 但不通过 validate_record：{exc}") from exc
        sources = record.get("sources") if isinstance(record.get("sources"), dict) else {}
        source_file = sources.get("source_file")
        migrated = record.copy()
        migrated["candidates"] = [
            {**candidate, "screening": records.normalize_screening_reasons(candidate["screening"])}
            for candidate in record["candidates"]
        ]
        return migrated, {
            "line_no": line_no,
            "already_v3": True,
            "old_source_file": source_file,
            "new_source_file": source_file,
            "kind": record.get("kind"),
            "candidates": len(record.get("candidates") or []),
            "incomplete": sum(
                1
                for candidate in record.get("candidates") or []
                if isinstance(candidate.get("migration"), dict)
                and candidate["migration"].get("incomplete") is True
            ),
            "missing": [],
            "old_attempts": {
                "total": 0,
                "with_known_candidate_id": 0,
                "without_candidate_id": 0,
                "with_unknown_candidate_id": 0,
                "unassigned": [],
            },
        }

    raw_sentence = record.get("raw_sentence")
    if not isinstance(raw_sentence, str) or not raw_sentence:
        raise _error(line_no, "旧主记录缺少非空 raw_sentence")
    tokens = _clean_tokens(record.get("sentence"), line_no)
    token_spans = _align_tokens(raw_sentence, tokens, line_no)
    blocks = _grounding_blocks(record, line_no)
    kind = _kind_from(record, blocks, line_no)
    old_source, new_source = _source_paths(record, source_root, line_no)
    sentence_span = _sentence_span(record, raw_sentence, line_no)

    line_no_source = record.get("source_line_no")
    if not _is_int(line_no_source) or line_no_source < 1:
        raise _error(line_no, f"旧记录 source_line_no 必须是正整数：{line_no_source!r}")

    backend = record.get("backend")
    candidate_backend = backend.strip().lower() if isinstance(backend, str) and backend.strip() else ""
    tools = candidate_backend if candidate_backend in KNOWN_BACKENDS else default_backend

    entries: dict[int, dict] = {}

    def add_entry(
        raw_index: Any, word: Any, bucket: str, item: dict, label: str
    ) -> None:
        token_index = _resolve_token_index(tokens, raw_index, word, line_no, label)
        if bucket == "match_tree":
            spans = item.get("char_spans")
            expected = list(token_spans[token_index])
            if isinstance(spans, list) and spans and expected not in [
                list(span) for span in spans if isinstance(span, list)
            ]:
                raise _error(
                    line_no,
                    f"{label} 的 char_spans 与按原句重建的位置 {expected} 冲突",
                )
        entry = entries.get(token_index)
        if entry is None:
            entry = {
                "grounding": [],
                "match_tree": [],
                "verdicts": [],
                "tools": tools,
                "raw_index": raw_index,
            }
            entries[token_index] = entry
        elif entry.get("raw_index") != raw_index:
            raise _error(
                line_no,
                f"词位 {token_index}:{tokens[token_index]} 同时对应旧下标 "
                f"{entry.get('raw_index')!r} 与 {raw_index!r}",
            )
        entry[bucket].append((raw_index, item))

    for block_name, block in blocks:
        candidates = block.get("candidates")
        if candidates is None:
            continue
        if not isinstance(candidates, list):
            raise _error(line_no, f"{block_name}.candidates 必须是数组")
        for position, item in enumerate(candidates, start=1):
            if not isinstance(item, dict):
                raise _error(line_no, f"{block_name}.candidates[{position}] 必须是对象")
            add_entry(
                item.get("index"),
                item.get("word"),
                "grounding",
                item,
                f"{block_name}.candidates[{position}]",
            )

    for position, item in enumerate(_walk_match_nodes(record.get("match_tree")), start=1):
        add_entry(
            item.get("index"),
            item.get("word"),
            "match_tree",
            item,
            f"match_tree 节点 {position}",
        )

    screening = record.get("screening")
    if not isinstance(screening, dict):
        screening = {}
    verdicts = screening.get("verdicts")
    if verdicts is not None:
        if not isinstance(verdicts, list):
            raise _error(line_no, "screening.verdicts 必须是数组")
        for position, item in enumerate(verdicts, start=1):
            if not isinstance(item, dict):
                raise _error(line_no, f"screening.verdicts[{position}] 必须是对象")
            add_entry(
                item.get("index"),
                item.get("word"),
                "verdicts",
                item,
                f"screening.verdicts[{position}]",
            )

    if not entries:
        raise _error(line_no, "旧主记录中没有任何候选来源（grounding/match_tree/verdicts）")

    attempts = _attempts(record)
    known_candidate_ids: set[str] = set()
    candidates: list[dict] = []
    incomplete: list[dict[str, Any]] = []
    missing_report: list[dict[str, Any]] = []
    for index, token_index in enumerate(sorted(entries), start=1):
        entry = entries[token_index]
        candidate, _ = _candidate_from_entry(
            entry,
            token_index,
            tokens,
            token_spans,
            attempts,
            screening,
            line_no,
            index,
        )
        candidates.append(candidate)
        known_candidate_ids.update(
            candidate_id
            for _, item in entry["grounding"]
            if (candidate_id := _candidate_id(item))
        )
        if candidate.get("migration", {}).get("incomplete") is True:
            incomplete.append(
                {
                    "candidate_index": index,
                    "token_index": token_index,
                    "word": candidate["word"],
                    "missing": candidate["migration"]["missing"],
                }
            )
            missing_report.append(
                {
                    "candidate_index": index,
                    "token_index": token_index,
                    "reasons": candidate["migration"]["missing"],
                }
            )

    result = {
        "version": records.program_version(),
        "schema_version": records.SCHEMA_VERSION,
        "kind": kind,
        "sentence": raw_sentence,
        "tokens": tokens,
        "sources": {
            "source_file": new_source,
            "source_line_no": line_no_source,
            "source_document_no": record.get("source_document_no"),
            "sentence_span": sentence_span,
        },
        "filter_methods": record.get("filter_methods")
        if isinstance(record.get("filter_methods"), list)
        else [],
        "candidates": candidates,
    }
    for key in ("sampled_words", "sampled_word", "line_no", "input_line_no"):
        if key in record:
            result[key] = record[key]
    try:
        records.validate_record(result)
    except ValueError as exc:
        raise _error(line_no, f"生成记录未通过 validate_record：{exc}") from exc

    report = {
        "line_no": line_no,
        "already_v3": False,
        "old_source_file": old_source,
        "new_source_file": new_source,
        "kind": kind,
        "candidates": len(candidates),
        "incomplete": len(incomplete),
        "incomplete_candidates": incomplete,
        "missing": missing_report,
        "old_attempts": _summarize_unassigned_attempts(attempts, known_candidate_ids),
    }
    return result, report


def _looks_like_v3(record: dict) -> bool:
    return records.is_v3_record(record) or record.get("schema_version") == records.SCHEMA_VERSION


def _is_legacy_main_record(record: dict) -> bool:
    version = record.get("extract_schema_version")
    if isinstance(version, str):
        if version.startswith("2."):
            return True
        # 显式写了其它版本就是另一套结构，不能凭 grounding/match_tree 猜成 2.x。
        return False
    if any(key.endswith("_grounding") for key in record):
        return True
    if "match_tree" in record:
        return True
    screening = record.get("screening")
    return isinstance(screening, dict) and isinstance(screening.get("verdicts"), list)


def _check_record_shape(record: Any, line_no: int) -> tuple[bool, bool]:
    if not isinstance(record, dict):
        raise _error(line_no, "JSON 行必须是对象")
    if "pair_schema_version" in record or record.get("scope") in {"pair", "sentence_pair"}:
        raise _error(line_no, "输入包含句对/非主记录，不能迁移；请传入旧 extract 主文件")
    already_v3 = _looks_like_v3(record)
    if already_v3:
        if not records.is_v3_record(record):
            raise _error(line_no, "schema_version=3.0 但记录结构不完整")
        return True, False
    legacy = _is_legacy_main_record(record)
    if not legacy:
        raise _error(
            line_no,
            "不是可迁移的 2.x extract 主记录（缺少 extract_schema_version=2.x、"
            "旧 grounding/match_tree 或 screening.verdicts）",
        )
    return False, True


def _atomic_text_writer(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
        delete=False,
    )
    return handle


def migrate_file(
    input_path: Path,
    output_path: Path,
    source_root: Path,
    overwrite: bool = False,
    default_backend: str = "unknown",
) -> dict[str, Any]:
    """迁移一个文件；成功后才原子替换输出，失败时删除临时文件。"""
    input_path = Path(input_path)
    output_path = Path(output_path)
    source_root = Path(source_root)
    if input_path.resolve() == output_path.resolve():
        raise MigrationError(0, "OUTPUT 不能与 INPUT 相同；禁止覆盖输入文件")
    if output_path.exists() and not overwrite:
        raise MigrationError(0, f"输出已存在：{output_path}；如确认覆盖请加 --overwrite")
    report_path = Path(str(output_path) + ".migration.jsonl")
    if report_path.resolve() == input_path.resolve():
        raise MigrationError(0, f"迁移报告路径与 INPUT 相同：{report_path}")
    if report_path.exists() and not overwrite:
        raise MigrationError(
            0, f"迁移报告已存在：{report_path}；如确认覆盖请加 --overwrite"
        )

    if not input_path.is_file():
        raise MigrationError(0, f"输入文件不存在：{input_path}")

    try:
        output_handle = _atomic_text_writer(output_path)
    except Exception:
        raise
    try:
        report_handle = _atomic_text_writer(report_path)
    except Exception:
        output_handle.close()
        Path(output_handle.name).unlink(missing_ok=True)
        raise
    stats: dict[str, Any] = {
        "input_lines": 0,
        "records": 0,
        "candidates": 0,
        "incomplete": 0,
        "v3_passthrough": 0,
    }
    try:
        with input_path.open("r", encoding="utf-8-sig") as source, output_handle as out, report_handle as report_out:
            for line_no, line in enumerate(source, start=1):
                if not line.strip():
                    continue
                stats["input_lines"] += 1
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise _error(line_no, f"JSON 解析失败：{exc.msg}（列 {exc.colno}）") from exc
                already_v3, _ = _check_record_shape(record, line_no)
                migrated, report = _build_record(
                    record, source_root, line_no, already_v3, default_backend
                )
                out.write(json.dumps(migrated, ensure_ascii=False) + "\n")
                report_out.write(json.dumps(report, ensure_ascii=False) + "\n")
                stats["records"] += 1
                stats["candidates"] += len(migrated.get("candidates") or [])
                stats["incomplete"] += report.get("incomplete", 0)
                if already_v3:
                    stats["v3_passthrough"] += 1
        report_temp = Path(report_handle.name)
        output_temp = Path(output_handle.name)
        backups: list[tuple[Path, Path]] = []
        published: list[Path] = []
        try:
            for target in (report_path, output_path):
                if target.exists():
                    backup = target.with_name(f".{target.name}.bak-{uuid.uuid4().hex}")
                    os.replace(target, backup)
                    backups.append((target, backup))
            os.replace(report_temp, report_path)
            published.append(report_path)
            os.replace(output_temp, output_path)
            published.append(output_path)
        except Exception:
            for target in published:
                if not any(target == original for original, _ in backups):
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
            for target, backup in backups:
                try:
                    target.unlink(missing_ok=True)
                    os.replace(backup, target)
                except OSError:
                    pass
            raise
        else:
            for _, backup in backups:
                try:
                    backup.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        for handle in (output_handle, report_handle):
            try:
                handle.close()
            except Exception:
                pass
            try:
                Path(handle.name).unlink(missing_ok=True)
            except Exception:
                pass
        raise
    stats["output"] = str(output_path)
    stats["report"] = str(report_path)
    stats["tools_backend"] = default_backend
    return stats


def _manifest_backend(input_path: Path) -> str:
    """从同名 extract manifest 取实际句法后端；内容或哈希不匹配时返回 unknown。"""
    manifest_path = input_path.parent / f"{input_path.stem}.extract-manifest.json"
    if not manifest_path.is_file():
        return "unknown"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "unknown"
    if not isinstance(manifest, dict):
        return "unknown"
    main = manifest.get("main")
    expected = manifest.get("main_sha256")
    # 只有文件名与哈希同时匹配才能证明这份 manifest 描述的就是当前输入。
    if not isinstance(main, str) or Path(main).name != input_path.name:
        return "unknown"
    if not isinstance(expected, str) or len(expected) != 64:
        return "unknown"
    digest = hashlib.sha256(input_path.read_bytes()).hexdigest()
    if digest != expected:
        return "unknown"
    backend = manifest.get("backend")
    if isinstance(backend, str) and backend.strip().lower() in KNOWN_BACKENDS:
        return backend.strip().lower()
    return "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "把旧 extract 主文件（schema 2.x）迁移为 v3，并把无法无损恢复的证据写入 "
            "<OUTPUT>.migration.jsonl。"
        )
    )
    parser.add_argument("input", help="旧 extract 主文件（UTF-8 JSONL）")
    parser.add_argument("output", help="新的 v3 主文件；不能与 INPUT 相同")
    parser.add_argument(
        "--source-root",
        required=True,
        help="解析旧 source_file 相对路径的根目录；已是绝对路径的 source_file 保持不变",
    )
    parser.add_argument(
        "--backend",
        default=None,
        help="旧记录缺少 backend 时写入 role_extract.tools 的句法后端；默认读取同名 manifest，"
        "仍无证据则写 unknown",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="允许覆盖已存在的 OUTPUT；INPUT 始终不允许被覆盖",
    )
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        input_path = Path(args.input)
        cli_backend = (args.backend or "").strip().lower()
        if cli_backend and cli_backend not in KNOWN_BACKENDS:
            raise MigrationError(
                0,
                f"--backend 只接受 {sorted(KNOWN_BACKENDS)}，收到 {args.backend!r}",
            )
        backend = cli_backend or _manifest_backend(input_path)
        stats = migrate_file(
            input_path,
            Path(args.output),
            Path(args.source_root).expanduser().resolve(),
            overwrite=args.overwrite,
            default_backend=backend,
        )
    except MigrationError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    print(
        f"迁移完成：输入行 {stats['input_lines']}，输出记录 {stats['records']}，"
        f"候选 {stats['candidates']}，incomplete {stats['incomplete']}，"
        f"工具后端 {stats['tools_backend']}，报告 {stats['report']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
