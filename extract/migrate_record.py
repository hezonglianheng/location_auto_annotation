# encoding: utf8

"""旧 extract 主记录的候选转换与 v3 记录构建。

逐候选核对 grounding、role_checks、attempt、screening 证据，标记不完整/歧义迁移，
并组装、校验 v3 主记录。读写与 CLI 流程见 ``old_results_migrate.py``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from extract import records
from extract.migrate_normalize import (
    KNOWN_BACKENDS,
    NEGATIVE_CANDIDATE_STATUSES,
    ROLE_ALIASES,
    ROLE_NAMES,
    _align_tokens,
    _attempts,
    _candidate_id,
    _clean_tokens,
    _error,
    _grounding_blocks,
    _is_int,
    _kind_from,
    _lexeme_status,
    _resolve_token_index,
    _role_from_item,
    _rule_from_item,
    _screening_from_verdict,
    _sentence_span,
    _source_paths,
    _summarize_unassigned_attempts,
    _walk_match_nodes,
)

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
