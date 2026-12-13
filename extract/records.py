# encoding: utf8
"""v3 语料记录的纯数据契约：版本、校验、准入与三阶段证据序列化。

只依赖标准库；不导入 config、后端或词网，避免与调用方形成循环导入。
业务模块只读这里的常量与函数，旧格式升级不在此模块发生。
"""

from __future__ import annotations

import functools
import importlib.metadata
import os
import tomllib
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查时导入
    from syntax_backend.types import Candidate, RoleValue, SelectionResult

SCHEMA_VERSION = "3.0"
"""主文件与 manifest 共用的语料结构版本。"""

ROLES = ("figure", "ground", "event")
KINDS = frozenset({"direction", "localization"})
STAGE_STATUSES = frozenset({"pass", "fail", "skip"})
SCREENING_STATUSES = frozenset({"pass", "fail", "skip", "no_llm", "limit", "error"})
SUMMARY_PRIORITY = ("error", "limit", "pass", "no_llm", "fail", "skip")
"""只读汇总的优先级；落盘不写第二份准入开关。"""

GRAMMAR_SEMANTIC = "grammar_semantic"
"""合并后的句法语义判定键：原 ``grammatical``（语法）与 ``semantic``（一般语义）两项。"""
GRAMMAR_SEMANTIC_REASON = "grammar_semantic_reason"
"""合并后的句法语义理由键：原 ``grammar_reason`` 与 ``semantic_reason``。"""
LEGACY_GRAMMAR_KEYS = ("grammatical", "grammar")
"""旧判定的语法键：逐词 verdict 用 ``grammatical``，v3 落盘块用 ``grammar``。"""
LEGACY_SEMANTIC_KEYS = ("semantic", "spatial_coherent")
"""旧判定的语义键：v3 落盘块用 ``semantic``，更早的结果用 ``spatial_coherent``。"""
LEGACY_GRAMMAR_REASON_KEYS = ("grammar_reason",)
LEGACY_SEMANTIC_REASON_KEYS = ("semantic_reason", "spatial_reason")


@functools.lru_cache(maxsize=1)
def program_version() -> str:
    """写出程序版本：优先源码仓库的 ``pyproject.toml``，其次已安装包元数据。

    两者都不可用时返回非空 ``"unknown"`` 并只警告一次；不伪造版本号。
    """
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    try:
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)
        project = data.get("project")
        version = project.get("version") if isinstance(project, dict) else None
        if isinstance(version, str) and version.strip():
            return version.strip()
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        # 源码树不完整（未带 pyproject.toml）或文件损坏时，继续尝试包元数据。
        pass
    try:
        version = importlib.metadata.version("direction-verb-extraction")
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError):
        pass
    else:
        if version.strip():
            return version.strip()
    warnings.warn(
        "无法确定程序版本：pyproject.toml 不可用且未找到 direction-verb-extraction 包元数据；"
        "记录中写入 'unknown'",
        stacklevel=2,
    )
    return "unknown"


def role_record(
    role: "RoleValue | None", index_map: dict[int, int] | None = None
) -> dict | None:
    """把一个角色序列化为可写 JSON 的字典；下标统一到非空白 token 空间。"""
    if role is None:
        return None
    indices = list(role.token_indices)
    head = role.head_index
    if index_map is not None:
        indices = [index_map[index] for index in indices]
        head = index_map[head]
    return {
        "index": head,
        "head_index": head,
        "word": role.word,
        "lemma": getattr(role, "lemma", None) or role.word,
        "upos": getattr(role, "upos", None) or "",
        "token_indices": indices,
        "char_spans": [list(span) for span in role.char_spans],
        "phrase": role.phrase,
    }


def _mapped_roles(candidate: "Candidate", index_map: dict[int, int]) -> dict[str, dict | None]:
    return {role: role_record(candidate.role(role), index_map) for role in ROLES}


def _attempt_with_roles(
    attempt: dict,
    candidate: "Candidate | None",
    index_map: dict[int, int],
) -> dict:
    item = dict(attempt)
    if candidate is not None:
        item["roles"] = _mapped_roles(candidate, index_map)
        item["requirements"] = dict(candidate.requirements)
    return item


def _check_records(attempt: dict) -> dict[str, dict]:
    checks = attempt.get("role_checks")
    if not isinstance(checks, dict):
        return {}
    return {
        role: dict(value)
        for role, value in checks.items()
        if role in ROLES and isinstance(value, dict)
    }


def stage_evidence(
    result: "SelectionResult",
    index_map: dict[int, int],
    backend: str,
) -> dict[str, Any]:
    """把一个锚点的尝试记录整理成 ``role_extract`` / ``lexeme_check`` / ``attempts``。

    选取顺序：选中的候选 → 最后一次真正构造出的结构解。尾部规则“无结构匹配”
    不能抹掉前面实际执行过的角色与词网检查。
    """
    attempt_candidates = tuple(getattr(result, "attempt_candidates", ()))
    attempts = [
        _attempt_with_roles(
            attempt,
            attempt_candidates[pos] if pos < len(attempt_candidates) else None,
            index_map,
        )
        for pos, attempt in enumerate(result.attempts)
    ]
    evidence = result.selected
    evidence_pos: int | None = None
    if evidence is not None:
        evidence_pos = len(attempts) - 1 if attempts else None
    else:
        for pos in range(len(attempts) - 1, -1, -1):
            candidate = attempt_candidates[pos] if pos < len(attempt_candidates) else None
            if candidate is not None:
                evidence = candidate
                evidence_pos = pos
                break
    if evidence is None:
        return {
            "role_extract": {"status": "fail", "tools": backend, "roles": {}, "rule": {}},
            "lexeme_check": {"status": "skip"},
            "attempts": attempts,
        }
    rule = {
        "name": evidence.rule_id,
        "variant": evidence.variant_id,
        "requirement": dict(evidence.requirements),
    }
    check_attempt = attempts[evidence_pos] if evidence_pos is not None else {}
    records = _check_records(check_attempt)
    selected = bool(result.status == "selected")
    role_extract = {
        "status": "pass",
        "tools": backend,
        "roles": _mapped_roles(evidence, index_map),
        "rule": rule,
    }
    if not records:
        # 结构解存在却没有检查记录：说明该步骤没有执行完（工程故障），不能记成通过。
        return {
            "role_extract": role_extract,
            "lexeme_check": {"status": "skip"},
            "attempts": attempts,
        }
    return {
        "role_extract": role_extract,
        "lexeme_check": {"status": "pass" if selected else "fail", "records": records},
        "attempts": attempts,
    }


def _bool_or_none(value: Any, field: str) -> None:
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"{field} 必须是布尔值或 null，收到 {value!r}")


def _first_present(block: dict, keys: tuple[str, ...]):
    """按顺序取第一个存在的键；显式 False/None 不能被当成缺键（不能用 or 链）"""
    for key in keys:
        if key in block:
            return block[key]
    return None


def extractable_reason(block: Any) -> str:
    """新键即使为空也优先；仅旧筛选记录回读 reason。"""
    if not isinstance(block, dict):
        return ""
    value = block.get("extractable_reason", block.get("reason"))
    return value if isinstance(value, str) else ""


def normalize_screening_reasons(block: dict) -> dict:
    """复制筛选判定及其历史，仅重命名筛选理由，不改原始证据和状态。"""
    result = block.copy()
    if "reason" in result:
        result["extractable_reason"] = extractable_reason(result)
        del result["reason"]
    for key in ("retry_history", "verdicts"):
        if isinstance(result.get(key), list):
            result[key] = [
                normalize_screening_reasons(item) if isinstance(item, dict) else item
                for item in result[key]
            ]
    return result


def grammar_semantic_value(block: Any) -> bool | None:
    """读出一条判定/落盘块里的句法语义结论（只写新键，读取兼容旧键）。

    - 新键 ``grammar_semantic`` 存在时以它为准：显式 False/None 不会被旧键翻掉。
    - 只有旧键时按原准入口径合并：``grammatical``/``grammar`` 与
      ``semantic``/``spatial_coherent`` 任一明确为 False 即 False，两者都为 True
      才是 True，其余（缺键、None、脏值）一律 None。

    旧键不要求成对出现：旧 ``verdict_status`` 对 ``grammatical=False`` 而语义键缺失
    的输入本来就判 false，这里必须保持同一结论，不能把明确的 False 吞成 None。

    旧键合并只是**历史准入状态的等价投影**，不代表用合并后的判据重判过旧语料：
    旧 ``semantic`` 判的是空间自洽，新 ``grammar_semantic`` 判的是一般语义。
    """
    if not isinstance(block, dict):
        return None
    if GRAMMAR_SEMANTIC in block:
        value = block[GRAMMAR_SEMANTIC]
        return value if isinstance(value, bool) else None
    grammar = _first_present(block, LEGACY_GRAMMAR_KEYS)
    semantic = _first_present(block, LEGACY_SEMANTIC_KEYS)
    if grammar is False or semantic is False:
        return False
    if grammar is True and semantic is True:
        return True
    return None


def grammar_semantic_reason(block: Any) -> str:
    """句法语义理由：新键优先，缺键时把旧的语法/语义两段理由拼起来。"""
    if not isinstance(block, dict):
        return ""
    if isinstance(block.get(GRAMMAR_SEMANTIC_REASON), str):
        return block[GRAMMAR_SEMANTIC_REASON]
    parts = [
        reason
        for reason in (
            _first_present(block, LEGACY_GRAMMAR_REASON_KEYS),
            _first_present(block, LEGACY_SEMANTIC_REASON_KEYS),
        )
        if isinstance(reason, str) and reason.strip()
    ]
    return "；".join(parts)


def _check_stage(candidate: dict, name: str, index: int) -> None:
    stage = candidate.get(name)
    if not isinstance(stage, dict):
        raise ValueError(f"候选 {index} 缺少 {name} 对象")
    status = stage.get("status")
    if status not in STAGE_STATUSES:
        raise ValueError(f"候选 {index} 的 {name}.status 非法：{status!r}")
    if name == "role_extract":
        tools = stage.get("tools")
        if not isinstance(tools, str) or not tools.strip():
            raise ValueError(f"候选 {index} 的 role_extract.tools 必须是非空字符串")
        if status != "skip":
            roles = stage.get("roles")
            if not isinstance(roles, dict):
                raise ValueError(f"候选 {index} 的 role_extract.roles 必须是对象")
            rule = stage.get("rule")
            if not isinstance(rule, dict):
                raise ValueError(f"候选 {index} 的 role_extract.rule 必须是对象")
            if status == "pass":
                if not any(isinstance(roles.get(role), dict) for role in ROLES):
                    raise ValueError(f"候选 {index} 的 role_extract.status=pass 但没有任何角色证据")
                if not isinstance(rule.get("name"), str) or not rule.get("name"):
                    raise ValueError(f"候选 {index} 的 role_extract.status=pass 但缺少规则名")
    elif name == "lexeme_check":
        if status != "skip":
            records = stage.get("records")
            if not isinstance(records, dict) or not records:
                raise ValueError(f"候选 {index} 的 lexeme_check.records 不能为空")


def align_token_spans(sentence: str, tokens: list[str]) -> list[list[int]] | None:
    """按 tokens 顺序在 sentence 中定位字符 span；无法无损对齐时返回 ``None``。

    仅允许 token 之间与句尾存在空白；token 必须按给定顺序出现。该 helper 只做
    标准库字符串查找，不依赖分词器，供记录校验判断 ``token_index`` 对应哪一次出现。
    """
    if not isinstance(sentence, str) or not sentence:
        return None
    if not isinstance(tokens, list) or not tokens:
        return None
    spans: list[list[int]] = []
    cursor = 0
    for token in tokens:
        if not isinstance(token, str) or not token:
            return None
        found = sentence.find(token, cursor)
        if found < 0:
            return None
        if sentence[cursor:found].strip():
            return None
        spans.append([found, found + len(token)])
        cursor = found + len(token)
    if sentence[cursor:].strip():
        return None
    return spans


def _check_screening(candidate: dict, index: int, migrated: bool) -> None:
    block = candidate.get("screening")
    if not isinstance(block, dict):
        raise ValueError(f"候选 {index} 缺少 screening 对象")
    status = block.get("status")
    if status not in SCREENING_STATUSES:
        raise ValueError(f"候选 {index} 的 screening.status 非法：{status!r}")
    new_shape = GRAMMAR_SEMANTIC in block
    legacy_shape = any(key in block for key in (*LEGACY_GRAMMAR_KEYS, *LEGACY_SEMANTIC_KEYS))
    if not new_shape and not legacy_shape:
        raise ValueError(
            f"候选 {index} 的 screening 缺少 {GRAMMAR_SEMANTIC}"
            "（旧的 grammar + semantic 双键仍可读）"
        )
    if new_shape:
        _bool_or_none(block.get(GRAMMAR_SEMANTIC), f"候选 {index} 的 screening.{GRAMMAR_SEMANTIC}")
    else:
        # 旧块里实际存在的键仍按原类型校验，避免脏值经合并被静默吞掉；
        # 不要求两个旧键成对出现（旧验证也不要求，缺一个按未知处理）。
        for key in (*LEGACY_GRAMMAR_KEYS, *LEGACY_SEMANTIC_KEYS):
            if key in block:
                _bool_or_none(block[key], f"候选 {index} 的 screening.{key}")
    _bool_or_none(block.get("extractable"), f"候选 {index} 的 screening.extractable")
    results = (block.get("extractable"), grammar_semantic_value(block))
    if status == "pass" and not all(value is True for value in results):
        raise ValueError(
            f"候选 {index} 的 screening.status=pass 但 extractable 与 {GRAMMAR_SEMANTIC} 未全部为 true"
        )
    if status == "fail" and not any(value is False for value in results):
        raise ValueError(
            f"候选 {index} 的 screening.status=fail 但 extractable 与 {GRAMMAR_SEMANTIC} 没有 false"
        )
    role = candidate.get("role_extract") or {}
    lexeme = candidate.get("lexeme_check") or {}
    if status in {"pass", "fail"} and any(value is None for value in results):
        raise ValueError(
            f"候选 {index} 的 screening.status={status} 但 extractable 或 {GRAMMAR_SEMANTIC} 为 null"
        )
    if not migrated:
        if status in {"pass", "fail", "no_llm"} and (
            role.get("status") != "pass" or lexeme.get("status") != "pass"
        ):
            raise ValueError(f"候选 {index} 有判定/待筛状态但前序未全部 pass")
        if role.get("status") == "fail" and lexeme.get("status") != "skip":
            raise ValueError(f"候选 {index} 角色提取失败时词网检查必须为 skip")
        if lexeme.get("status") == "fail" and role.get("status") != "pass":
            raise ValueError(f"候选 {index} 词网检查失败时角色提取必须为 pass")
        if (
            role.get("status") == "pass"
            and lexeme.get("status") == "pass"
            and status == "skip"
            and candidate.get("error") is None
        ):
            raise ValueError(f"候选 {index} 前序均通过时不能把筛选状态留成 skip")
    error = candidate.get("error")
    if error is not None and not (
        isinstance(error, dict) and isinstance(error.get("stage"), str) and isinstance(error.get("reason"), str)
    ):
        raise ValueError(f"候选 {index} 的 error 必须是 {{stage, reason}} 对象")


def validate_record(record: dict) -> None:
    """校验一条 v3 记录；任何结构问题都抛 ``ValueError``（带候选序号）。"""
    if not isinstance(record, dict):
        raise ValueError("记录必须是对象")
    version = record.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("version 必须是非空字符串")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"schema_version 必须是 {SCHEMA_VERSION!r}，收到 {record.get('schema_version')!r}")
    if record.get("kind") not in KINDS:
        raise ValueError(f"kind 必须是 {sorted(KINDS)} 之一，收到 {record.get('kind')!r}")
    sentence = record.get("sentence")
    tokens = record.get("tokens")
    if not isinstance(sentence, str) or not sentence:
        raise ValueError("sentence 必须是非空原句字符串")
    if not isinstance(tokens, list) or not tokens or not all(isinstance(t, str) for t in tokens):
        raise ValueError("tokens 必须是非空字符串数组")
    aligned_spans = align_token_spans(sentence, tokens)
    sources = record.get("sources")
    if not isinstance(sources, dict):
        raise ValueError("sources 必须是对象")
    source_file = sources.get("source_file")
    if not isinstance(source_file, str) or not os.path.isabs(source_file):
        raise ValueError(f"sources.source_file 必须是绝对路径，收到 {source_file!r}")
    line_no = sources.get("source_line_no")
    if not isinstance(line_no, int) or isinstance(line_no, bool) or line_no < 1:
        raise ValueError(f"sources.source_line_no 必须是正整数，收到 {line_no!r}")
    span = sources.get("sentence_span")
    if not (
        isinstance(span, list)
        and len(span) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) for v in span)
        and 0 <= span[0] <= span[1]
    ):
        raise ValueError(f"sources.sentence_span 必须是合法半开区间，收到 {span!r}")
    candidates = record.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("candidates 必须是非空数组")

    previous_token = -1
    previous_start = -1
    for expected, candidate in enumerate(candidates, start=1):
        if not isinstance(candidate, dict):
            raise ValueError(f"候选 {expected} 必须是对象")
        index = candidate.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            raise ValueError(
                f"候选 {expected} 的 index 必须是整数（不能是布尔值或浮点数），收到 {index!r}"
            )
        if index != expected:
            raise ValueError(f"候选 index 必须从 1 连续编号：期望 {expected}，收到 {index!r}")
        word = candidate.get("word")
        if not isinstance(word, str) or not word:
            raise ValueError(f"候选 {expected} 的 word 必须是非空字符串")
        token_index = candidate.get("token_index")
        if not isinstance(token_index, int) or isinstance(token_index, bool) or token_index < 0:
            raise ValueError(f"候选 {expected} 的 token_index 必须是非负整数")
        if token_index <= previous_token:
            raise ValueError(f"候选 {expected} 的 token_index 必须严格递增")
        previous_token = token_index
        if token_index >= len(tokens):
            raise ValueError(f"候选 {expected} 的 token_index 越界：{token_index} >= {len(tokens)}")
        span = candidate.get("span")
        if not (
            isinstance(span, list)
            and len(span) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in span)
            and 0 <= span[0] < span[1] <= len(sentence)
        ):
            raise ValueError(f"候选 {expected} 的 span 非法：{span!r}")
        if sentence[span[0] : span[1]] != word:
            raise ValueError(f"候选 {expected} 的 span 原文与 word 不一致")
        if tokens[token_index] != word:
            raise ValueError(f"候选 {expected} 的 tokens[token_index] 与 word 不一致")
        if span[0] <= previous_start:
            raise ValueError(f"候选 {expected} 的 span 必须按出现顺序严格递增")
        if aligned_spans is not None and span != aligned_spans[token_index]:
            raise ValueError(
                f"候选 {expected} 的 span 与 token_index={token_index} 的原文位置不一致："
                f"期望 {aligned_spans[token_index]!r}，实际 {span!r}"
            )
        previous_start = span[0]
        _check_stage(candidate, "role_extract", expected)
        _check_stage(candidate, "lexeme_check", expected)
        migration = candidate.get("migration")
        migrated = isinstance(migration, dict) and migration.get("incomplete") is True
        _check_screening(candidate, expected, migrated)


def is_v3_record(record: dict) -> bool:
    """是否为候选级 v3 记录（consumer 视图、旧记录返回 False）。"""
    return (
        isinstance(record, dict)
        and record.get("schema_version") == SCHEMA_VERSION
        and isinstance(record.get("candidates"), list)
        and isinstance(record.get("sources"), dict)
        and isinstance(record.get("tokens"), list)
        and isinstance(record.get("sentence"), str)
    )


def eligible_candidates(record: dict) -> list[dict]:
    """可进入抽样、限额、对齐与诊断流程的候选（不修改记录）。"""
    result: list[dict] = []
    for candidate in record.get("candidates") or ():
        if not isinstance(candidate, dict):
            continue
        if isinstance(candidate.get("error"), dict):
            continue
        migration = candidate.get("migration")
        if isinstance(migration, dict) and migration.get("incomplete") is True:
            continue
        role = candidate.get("role_extract") or {}
        lexeme = candidate.get("lexeme_check") or {}
        screening = candidate.get("screening") or {}
        if role.get("status") != "pass" or lexeme.get("status") != "pass":
            continue
        if screening.get("status") not in {"pass", "no_llm"}:
            continue
        result.append(candidate)
    return result


def summary_status(record: dict) -> str:
    """整句只读汇总（error > limit > pass > no_llm > fail > skip），不用于准入。"""
    statuses = {
        (candidate.get("screening") or {}).get("status")
        for candidate in record.get("candidates") or ()
        if isinstance(candidate, dict)
    }
    for status in SUMMARY_PRIORITY:
        if status in statuses:
            return status
    return "skip"


def screening_from_verdict(verdict: dict) -> dict[str, Any]:
    """把现有 ``screen_items`` 返回值映射成 v3 的 ``screening`` 块。

    模型字段 ``grammar_semantic`` 落盘为同名键；旧判定/旧提示语的
    ``grammatical`` + ``semantic``（或 ``spatial_coherent``）按原准入口径合并读取
    （见 :func:`grammar_semantic_value`），落盘时不再保留两项旧键。
    """
    grammar_semantic = grammar_semantic_value(verdict)
    grammar_semantic = grammar_semantic if isinstance(grammar_semantic, bool) else None
    extractable = verdict.get("extractable")
    extractable = extractable if isinstance(extractable, bool) else None
    source = verdict.get("source") or "screening"
    # 先归一化布尔类型再定状态：脏值不能被当成"非 None 且非 False"而混成 pass。
    if source in {"error", "limit", "no_llm"}:
        status = source
    elif grammar_semantic is None or extractable is None:
        status = "error"
    elif not grammar_semantic or not extractable:
        status = "fail"
    else:
        status = "pass"
    return {
        "status": status,
        "grammar_semantic": grammar_semantic,
        "extractable": extractable,
        "source": source,
        "extractable_reason": extractable_reason(verdict),
        "grammar_semantic_reason": grammar_semantic_reason(verdict),
    }
