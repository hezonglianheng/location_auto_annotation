#!/usr/bin/env python3
# encoding: utf8
"""compare_extract_verdicts 的共享常量与文本展示辅助函数。"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

if __package__:
    from .verdict_status import STRICT_EFFECTIVE, STRICT_STATES
else:
    from verdict_status import STRICT_EFFECTIVE, STRICT_STATES

ROOT_DIR = Path(__file__).resolve().parents[2]
RESULTS_DIR = ROOT_DIR / "results" / "extract_result"
ANALYZE_RESULTS_DIR = ROOT_DIR / "analyze_results"
CSV_GLOB = "location_corpus_with_locative_split_*.screening_verdicts.csv"
COMPARISON_DIR_NAME = "compare_verdicts"
SUMMARY_FILENAME = "summary.md"
FILE_STATS_FILENAME = "file_stats.csv"
DELTA_STATS_FILENAME = "delta_stats.csv"
WORD_DELTA_STATS_FILENAME = "word_delta_stats.csv"
DEFAULT_MAX_FILES = 20
DATE_RE = re.compile(r"_(\d{8})\.screening_verdicts\.csv$")
LABEL_PREFIX_RE = re.compile(r"^location_corpus_with_locative_split_")

CSV_COLUMNS = [
    "JSONL行号",
    "原句",
    "源文件",
    "方位词",
    "方位词下标",
    "方位词字符偏移",
    "目标物",
    "参照物",
    "动词",
    "模型判定",
    "判定理由",
    "判定来源",
    "整句筛选状态",
    # v2 角色迁移追加列；旧 CSV 不含这些列时仍可读。
    "figure",
    "ground",
    "event",
    "requirements",
    "requirements_source",
    "roles_complete",
    "required_complete",
    "extract_schema_version",
    # v3 候选级追加列；旧 CSV 不含这些列时按空值处理。
    "candidate_index",
    "token_index",
    "role_status",
    "lexeme_status",
    "screening_status",
    "grammar_semantic",
    "candidate_error_stage",
    "candidate_error_reason",
    "migration_incomplete",
]
# 只要求比较所必需的列；判定来源、判定理由、整句筛选状态缺失时按空串处理，
# 避免旧版 CSV 仅因多/少一个展示列就无法比较。
CSV_REQUIRED = frozenset(
    {
        "JSONL行号",
        "原句",
        "源文件",
        "方位词",
        "方位词下标",
        "方位词字符偏移",
        "目标物",
        "参照物",
        "动词",
        "模型判定",
    }
)
CSV_STRICT_REQUIRED = frozenset(
    {"extractable", "grammar_semantic", "逐词判定来源"}
)
"""新版导出用于复算严格状态的三列。

严格 true 要求 ``extractable`` 与合并后的 ``grammar_semantic`` 都是 true；来源列
用于提前识别 error/limit/no_llm。三组严格列全无 = 旧版 CSV，严格指标记 N/A；
只出现一组的一部分 = 导出被截断/手工改坏，直接报错，避免把“缺列”静默当成
“字段缺失的 error”。
"""
CSV_LEGACY_STRICT_REQUIRED = frozenset(
    {"extractable", "grammatical", "spatial_coherent", "逐词判定来源"}
)
"""更早版本导出的四列组；读取时按契约合并 ``grammatical`` + ``spatial_coherent``。

新旧两组都齐全说明列组被混用/拼接，直接报错；不能猜哪组是权威。
"""
CSV_V3_STRICT_REQUIRED = frozenset(
    {"extractable", "grammar", "semantic", "逐词判定来源"}
)
"""旧 v3 导出的四列组；读取时按契约合并 ``grammar`` + ``semantic``。

合并口径与 ``grammar_semantic_value`` 完全一致（任一明确 False 即 False，
两者都 True 才 True），不在本模块另写一套。
"""
CSV_STRICT_GROUPS = (
    ("grammar_semantic", ("grammar_semantic",), CSV_STRICT_REQUIRED),
    ("grammatical", ("grammatical", "spatial_coherent"), CSV_LEGACY_STRICT_REQUIRED),
    ("grammar", ("grammar", "semantic"), CSV_V3_STRICT_REQUIRED),
)
"""严格状态列组的识别顺序：新单列、旧 ``grammatical`` 组、旧 v3 ``grammar`` 组。

每组给出「用于合并句法语义的列」和「复算严格状态所需的完整列」；只出现某组的
一半视为导出损坏，出现多组视为列组混用，都在读取行之前拒绝。
"""

DETAIL_COLUMNS = [
    "比较结果",
    "左侧行号",
    "右侧行号",
    "源文件",
    "原句",
    "方位词",
    "方位词字符偏移",
    "重复序号",
    "左方位词下标",
    "右方位词下标",
    "左目标物",
    "左参照物",
    "左动词",
    "右目标物",
    "右参照物",
    "右动词",
    "左判定",
    "右判定",
    "左严格状态",
    "右严格状态",
    "严格比较结果",
    "左extractable",
    "左grammar_semantic",
    "右extractable",
    "右grammar_semantic",
    "左逐词来源",
    "右逐词来源",
    "左整句状态",
    "右整句状态",
    "三元组是否变化",
    "左理由",
    "右理由",
    "左角色齐全",
    "左必填角色满足",
    "右角色齐全",
    "右必填角色满足",
    "左schema版本",
    "右schema版本",
]

LOCATIVE_COLUMNS = [
    "方位词",
    "共同",
    "原始相同",
    "原始不同",
    "严格共同",
    "严格相同",
    "严格不同",
    "有效共同",
    "有效相同",
    "左严格skip",
    "左严格unknown",
    "右严格skip",
    "右严格unknown",
    "仅左",
    "仅右",
]
LOCATIVE_ALIGNS = ["---"] + ["---:"] * 14
def verdict_text(value: bool | None) -> str:
    """原始 ``extractable`` 的三态文本：true / false / unknown。"""
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "unknown"


def strict_state_text(value: str | None) -> str:
    """严格状态的展示文本；不可计算时用 ``n/a``。"""
    return value if value else "n/a"


def strict_state_label(value: str | None) -> str:
    """严格状态的中文表头标签；只有 true/false 是有效判定。"""
    if value is None:
        return "n/a"
    return {"true": "严格true", "false": "严格false"}.get(value, value)


def is_effective_state(value: str | None) -> bool:
    return value in STRICT_EFFECTIVE


def _ratio_text(numerator: int, denominator: int, *, unavailable: str = "N/A (0/0)") -> str:
    if not denominator:
        return unavailable
    return f"{numerator / denominator * 100:.2f}% ({numerator}/{denominator})"


def _pct_text(numerator: int, denominator: int) -> str:
    """表格短占比：两位小数百分数；0 分母 N/A。"""
    if not denominator:
        return "N/A"
    return f"{numerator / denominator * 100:.2f}%"


def _format_strict_counts(counts: Counter[str]) -> str:
    if not counts:
        return "n/a"
    return ", ".join(f"{state}={counts.get(state, 0)}" for state in STRICT_STATES)
