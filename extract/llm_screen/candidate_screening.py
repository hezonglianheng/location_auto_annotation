# encoding: utf8
"""v3 候选级筛选：只把双前序通过的位置送 LLM，并按候选原地更新状态。

不裁树、不改候选顺序；模型字段在落盘时映射为 ``grammar_semantic`` /
``extractable``。旧判定（``grammatical`` / ``semantic``、``spatial_coherent``）
的读取统一走 :mod:`extract.records` 的合并口径，本模块不另写回退。
补判只处理选择器命中的候选，其余位置（含已通过项）保持原样。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from extract import records as record_schema
from extract.llm_screen.sentence_screening import SentenceScreener

ROLE_STAGE = "role_extract"
LEXEME_STAGE = "lexeme_check"
EMPTY_SCREENING = {
    "status": "skip",
    "grammar_semantic": None,
    "extractable": None,
    "source": "screening",
    "extractable_reason": "前序步骤未通过，未送 LLM",
    "grammar_semantic_reason": "",
}


def new_screening(*, status: str = "skip", reason: str = "") -> dict[str, Any]:
    block = dict(EMPTY_SCREENING)
    block["status"] = status
    if status in {"error", "limit", "no_llm"}:
        block["source"] = status
    if reason:
        block["extractable_reason"] = reason
    return block


def _can_screen(candidate: dict) -> bool:
    role = candidate.get(ROLE_STAGE) or {}
    lexeme = candidate.get(LEXEME_STAGE) or {}
    return role.get("status") == "pass" and lexeme.get("status") == "pass"


def _rule(candidate: dict) -> dict:
    role = candidate.get(ROLE_STAGE) or {}
    rule = role.get("rule")
    return rule if isinstance(rule, dict) else {}


def _grounding(candidate: dict) -> dict | None:
    roles = (candidate.get(ROLE_STAGE) or {}).get("roles")
    if not isinstance(roles, dict):
        return None
    requirement = _rule(candidate).get("requirement")
    requirement = requirement if isinstance(requirement, dict) else {}
    return {
        "candidates": [
            {
                "index": candidate.get("token_index"),
                "word": candidate.get("word"),
                "keep": True,
                "status": "selected",
                "figure": roles.get("figure"),
                "ground": roles.get("ground"),
                "event": roles.get("event"),
                "verb_optional": not bool(requirement.get("event", False)),
                "requirements": requirement,
                "selected_rule": _rule(candidate).get("name"),
                "selected_variant": _rule(candidate).get("variant"),
            }
        ]
    }


def candidate_item(sentence: str, candidate: dict, row: dict) -> dict:
    """组一条与现有批量筛选接口兼容的 item。"""
    return {
        "sentence": sentence,
        "target": {
            "word": candidate.get("word"),
            "index": candidate.get("token_index"),
        },
        "tree": [
            {
                "index": candidate.get("token_index"),
                "word": candidate.get("word"),
                "children": [],
            }
        ],
        "filter_methods": row.get("filter_methods") or [],
        "grounding": _grounding(candidate),
    }


def screen_candidates(
    rows: list[dict],
    screener: SentenceScreener | None,
    *,
    retry: Callable[[dict], bool] | None = None,
) -> dict[str, int]:
    """原位更新候选的 ``screening``；返回与旧补判入口同名的统计键。"""
    retry_mode = retry is not None
    tasks: list[tuple[int, int, dict]] = []
    slots: list[tuple[dict, int]] = []
    retried_rows: set[int] = set()
    stats = {
        "records": len(rows),
        "rows_rescreened": 0,
        "verdicts_retried": 0,
        "verdicts_updated": 0,
        "unmappable_verdicts": 0,
        "screened": 0,
        "failed": 0,
    }
    for row_index, row in enumerate(rows):
        for candidate_index, candidate in enumerate(row.get("candidates") or ()):
            if not isinstance(candidate, dict) or not _can_screen(candidate):
                continue
            if isinstance(candidate.get("error"), dict):
                continue
            migration = candidate.get("migration")
            if isinstance(migration, dict) and migration.get("incomplete") is True:
                continue
            block = candidate.get("screening")
            if not isinstance(block, dict):
                block = new_screening()
                candidate["screening"] = block
            if retry_mode:
                if not retry(block):  # type: ignore[misc]
                    continue
                retried_rows.add(row_index)
            elif block.get("status") != "no_llm":
                continue
            tasks.append((row_index, candidate_index, candidate_item(row.get("sentence") or "", candidate, row)))
            slots.append((row, candidate_index))
    stats["verdicts_retried"] = len(tasks)

    if not tasks:
        # 没有可送筛的位置：不建模型、不增加实际补判数，但仍要走后面的记录统计，
        # 否则全不合格的批次不会出现在 records/各状态分桶里。
        pass
    elif screener is None:
        reason = "未使用 LLM 筛选（未提供筛选器）"
        for row, candidate_index in slots:
            block = new_screening(status="no_llm", reason=reason)
            row["candidates"][candidate_index]["screening"] = block
    else:
        results = screener.screen_items([item for _, _, item in tasks])
        if len(results) != len(tasks):
            raise RuntimeError(
                f"筛选返回条数与输入不一致，拒绝落盘：{len(results)} != {len(tasks)}"
            )
        for (row, candidate_index), result in zip(slots, results):
            candidate = row["candidates"][candidate_index]
            old = record_schema.normalize_screening_reasons(candidate["screening"])
            if not isinstance(result, dict):
                raise RuntimeError(f"筛选返回非法结果：{result!r}")
            if result.get("index") != candidate.get("token_index") or result.get("word") != candidate.get("word"):
                stats["unmappable_verdicts"] += 1
                candidate["screening"] = new_screening(
                    status="error",
                    reason=(
                        "筛选结果与候选位置不一致："
                        f"返回 index={result.get('index')!r} word={result.get('word')!r}"
                    ),
                )
                continue
            history = old.get("retry_history")
            history = list(history) if isinstance(history, list) else []
            if retry_mode and result.get("source") != "llm":
                history.append(
                    {
                        "source": result.get("source"),
                        "extractable_reason": record_schema.extractable_reason(result),
                        "extractable": result.get("extractable"),
                        "grammar_semantic": record_schema.grammar_semantic_value(result),
                        "grammar_semantic_reason": record_schema.grammar_semantic_reason(result),
                    }
                )
                old["retry_history"] = history
                candidate["screening"] = old
                continue
            block = record_schema.screening_from_verdict(result)
            if history:
                block["retry_history"] = history
            candidate["screening"] = block
            stats["verdicts_updated"] += 1
            if block["status"] == "pass":
                stats["screened"] += 1
            else:
                stats["failed"] += 1

        stats["rows_rescreened"] = len(retried_rows) if retry_mode else len(rows)

    # 只要提供 screener，就为每条输入记录记一次句级分桶；三支都在这里汇合，
    # 且只调用一次，避免同一记录被重复计数。
    for row in rows:
        _note_stats(screener, _row_statuses(row))
    return stats


def _note_stats(screener: SentenceScreener | None, statuses: Iterable[str]) -> None:
    note = getattr(screener, "note_candidate_row", None)
    if callable(note):
        note(list(statuses))


def _row_statuses(row: dict) -> list[str]:
    return [
        (candidate.get("screening") or {}).get("status")
        for candidate in row.get("candidates") or ()
        if isinstance(candidate, dict) and _can_screen(candidate)
    ]
