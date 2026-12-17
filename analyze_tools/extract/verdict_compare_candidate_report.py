#!/usr/bin/env python3
# encoding: utf8
"""extract summary.md 的候选级统计、总体差异与逐词差异章节。"""

from __future__ import annotations

from typing import Any, Sequence

if __package__:
    from .verdict_compare_common import _pct_text, _ratio_text
    from .verdict_compare_detail import _md_table
    from .verdict_compare_models import LoadedFile
    from .verdict_compare_stats import (
        _field_stats,
        _stage_stats,
        _stats_block,
        _value_or_na,
        _word_stats,
        _word_status,
        _word_union,
        build_delta_rows,
    )
else:
    from verdict_compare_common import _pct_text, _ratio_text
    from verdict_compare_detail import _md_table
    from verdict_compare_models import LoadedFile
    from verdict_compare_stats import (
        _field_stats,
        _stage_stats,
        _stats_block,
        _value_or_na,
        _word_stats,
        _word_status,
        _word_union,
        build_delta_rows,
    )

def format_candidate_stats_sections(files: Sequence[LoadedFile]) -> list[str]:
    """summary.md 的候选级统计、总体差异与逐词差异章节。"""
    lines = [
        "",
        "## 单文件 v3 统计（全部记录和全部候选）",
        "",
        "- **这张表看什么**：不经过 consumer_view / 生产准入过滤，直接统计每个主文件的全部记录与 `candidates[]`，包含 fail / skip / no_llm / limit / error 与迁移不完整候选。",
        "- **怎么读**：`final pass` 要求三阶段全 pass 且无候选错误/迁移不完整；任一阶段 fail 记 `final fail`；其余记 `final skip`。句级 final pass 只需至少一个候选 pass。",
        "",
    ]
    summary_rows = []
    for item in files:
        block = _stats_block(item)
        candidate_final = block.get("candidate_final") or {}
        sentence_final = block.get("sentence_final") or {}
        eligible = block.get("eligible") or {}
        available = bool(block)
        sentences = int(block.get("sentences") or 0)
        candidates = int(block.get("candidates") or 0)

        def count_or_na(count: Any, available: bool = available) -> Any:
            return _value_or_na(count if available else None)

        def rate_or_na(
            count: Any, denominator: int, available: bool = available
        ) -> str:
            return _pct_text(int(count or 0), denominator) if available else "N/A"

        summary_rows.append(
            {
                "编号": f"{item.index:02d}",
                "文件标签": item.label,
                "格式": item.fmt,
                "句数": count_or_na(block.get("sentences")),
                "候选数": count_or_na(block.get("candidates")),
                "句final pass": count_or_na(sentence_final.get("pass")),
                "句final fail": count_or_na(sentence_final.get("fail")),
                "句final skip": count_or_na(sentence_final.get("skip")),
                "句final pass率": rate_or_na(sentence_final.get("pass", 0), sentences),
                "句final fail率": rate_or_na(sentence_final.get("fail", 0), sentences),
                "句final skip率": rate_or_na(sentence_final.get("skip", 0), sentences),
                "候选final pass": count_or_na(candidate_final.get("pass")),
                "候选final fail": count_or_na(candidate_final.get("fail")),
                "候选final skip": count_or_na(candidate_final.get("skip")),
                "候选final pass率": rate_or_na(candidate_final.get("pass", 0), candidates),
                "候选final fail率": rate_or_na(candidate_final.get("fail", 0), candidates),
                "候选final skip率": rate_or_na(candidate_final.get("skip", 0), candidates),
                "eligible候选": count_or_na(eligible.get("candidates")),
                "eligible候选率": rate_or_na(eligible.get("candidates", 0), candidates),
                "eligible句": count_or_na(eligible.get("sentences")),
                "eligible句率": rate_or_na(eligible.get("sentences", 0), sentences),
            }
        )
    lines.extend(
        _md_table(
            [
                "编号",
                "文件标签",
                "格式",
                "句数",
                "候选数",
                "句final pass",
                "句final fail",
                "句final skip",
                "句final pass率",
                "句final fail率",
                "句final skip率",
                "候选final pass",
                "候选final fail",
                "候选final skip",
                "候选final pass率",
                "候选final fail率",
                "候选final skip率",
                "eligible候选",
                "eligible候选率",
                "eligible句",
                "eligible句率",
            ],
            summary_rows,
            ["---", "---", "---"] + ["---:"] * 18,
        )
    )

    lines.extend(
        [
            "",
            "### 阶段状态（缺失证据记 N/A，不伪造 pass/skip）",
            "",
            "- **这张表看什么**：role_extract / lexeme_check / screening 三阶段各自 pass/fail/skip；screening 另列原始六态。旧格式没有阶段证据时整行记 N/A。",
            "",
        ]
    )
    stage_rows = []
    for item in files:
        candidates = int(_stats_block(item).get("candidates") or 0)
        has_stats = bool(_stats_block(item))
        for name in ("role_extract", "lexeme_check", "screening"):
            stage = _stage_stats(item, name)
            raw = stage.get("raw") or {}
            stage_rows.append(
                {
                    "编号": f"{item.index:02d}",
                    "文件标签": item.label,
                    "阶段": name,
                    "pass": _value_or_na(stage.get("pass") if stage else None),
                    "fail": _value_or_na(stage.get("fail") if stage else None),
                    "skip": _value_or_na(stage.get("skip") if stage else None),
                    "N/A": _value_or_na(stage.get("na") if stage else None),
                    "pass率": _pct_text(int(stage.get("pass", 0)), candidates)
                    if has_stats
                    else "N/A",
                    "fail率": _pct_text(int(stage.get("fail", 0)), candidates)
                    if has_stats
                    else "N/A",
                    "skip率": _pct_text(int(stage.get("skip", 0)), candidates)
                    if has_stats
                    else "N/A",
                    "N/A率": _pct_text(int(stage.get("na", 0)), candidates)
                    if has_stats
                    else "N/A",
                    "原始六态": (
                        "pass={}, fail={}, skip={}, no_llm={}, limit={}, error={}, N/A={}".format(
                            raw.get("pass", 0),
                            raw.get("fail", 0),
                            raw.get("skip", 0),
                            raw.get("no_llm", 0),
                            raw.get("limit", 0),
                            raw.get("error", 0),
                            stage.get("raw_na", 0),
                        )
                        if name == "screening" and stage
                        else "—"
                    ),
                }
            )
    lines.extend(
        _md_table(
            [
                "编号",
                "文件标签",
                "阶段",
                "pass",
                "fail",
                "skip",
                "N/A",
                "pass率",
                "fail率",
                "skip率",
                "N/A率",
                "原始六态",
            ],
            stage_rows,
            ["---", "---", "---"] + ["---:"] * 9,
        )
    )

    lines.extend(
        [
            "",
            "### screening 字段三态",
            "",
            "- **这张表看什么**：grammar_semantic / extractable 的 true/false/unknown。grammar_semantic 是语法+语义按契约合并的单一判定；null 或缺失记 unknown，不并进 false。",
            "",
        ]
    )
    field_rows = []
    for item in files:
        candidates = int(_stats_block(item).get("candidates") or 0)
        has_stats = bool(_stats_block(item))
        for name in ("grammar_semantic", "extractable"):
            values = _field_stats(item, name)
            field_rows.append(
                {
                    "编号": f"{item.index:02d}",
                    "文件标签": item.label,
                    "字段": name,
                    "true": _value_or_na(values.get("true") if values else None),
                    "false": _value_or_na(values.get("false") if values else None),
                    "unknown": _value_or_na(values.get("unknown") if values else None),
                    "true率": _pct_text(int(values.get("true", 0)), candidates)
                    if has_stats
                    else "N/A",
                    "false率": _pct_text(int(values.get("false", 0)), candidates)
                    if has_stats
                    else "N/A",
                    "unknown率": _pct_text(int(values.get("unknown", 0)), candidates)
                    if has_stats
                    else "N/A",
                }
            )
    lines.extend(
        _md_table(
            [
                "编号",
                "文件标签",
                "字段",
                "true",
                "false",
                "unknown",
                "true率",
                "false率",
                "unknown率",
            ],
            field_rows,
            ["---", "---", "---"] + ["---:"] * 6,
        )
    )

    lines.extend(
        [
            "",
            "## 多文件总体差异（相对第一个文件）",
            "",
            "- **这张表看什么**：以第一个文件为基准，逐个指标给出数量差与百分点差；百分点差使用未舍入比例计算，分母为 0 记 N/A。",
            "",
        ]
    )
    delta_rows = build_delta_rows(files)
    if delta_rows:
        lines.extend(
            _md_table(
                [
                    "对比文件",
                    "指标",
                    "基准数量",
                    "当前数量",
                    "数量差",
                    "基准占比",
                    "当前占比",
                    "百分点差",
                ],
                [
                    {
                        "对比文件": row["对比文件"],
                        "指标": row["metric"],
                        "基准数量": row["基准数量"],
                        "当前数量": row["当前数量"],
                        "数量差": f"{row['数量差']:+d}",
                        "基准占比": row["基准占比"],
                        "当前占比": row["当前占比"],
                        "百分点差": row["百分点差"],
                    }
                    for row in delta_rows
                ],
                ["---", "---"] + ["---:"] * 6,
            )
        )
    else:
        lines.append("N/A（至少需要两个带候选统计的文件）")

    lines.extend(
        [
            "",
            "## 逐词差异（词种并集）",
            "",
            "- **这张表看什么**：按 `candidate.word` 求各文件词种并集，比较含该词的句数、候选数、final pass/fail/skip 与 eligible 的数量和占比。同一句同词多次出现只算一句；一句可计入多个词。",
            "- **怎么读**：`新增` 表示基准没有、当前文件出现；`消失` 表示基准有、当前文件没有；候选指标分母是该词候选数，句子指标分母是含该词句数。以下按 final、句级 final、阶段、字段拆成四张表，避免单表过宽。",
            "- **逐词相对基准的完整数量差/占比差**：同目录 `word_delta_stats.csv` 包含每个词的全部 `by_word` 指标；列为 `基准文件, 对比文件, scope, word, metric, 基准数量, 当前数量, 数量差, 基准占比, 当前占比, 百分点差`，`scope` 固定为 `word`。缺失词的一侧数量为 0、占比为 `N/A`，因此新增/消失词也能直接看出差量。",
            "",
        ]
    )
    word_union = _word_union(files)
    word_rows = []
    base = files[0]
    for word in word_union:
        for index, item in enumerate(files):
            block = _word_stats(item, word)
            has_stats = isinstance(item.stats, dict)
            candidate_final = block.get("candidate_final") or {}
            eligible = block.get("eligible") or {}
            candidates = int(block.get("candidates") or 0)
            sentences = int(block.get("sentences") or 0)
            word_rows.append(
                {
                    "词": word,
                    "词状态": _word_status(base, item, word, index),
                    "文件标签": item.label,
                    "含词句数": sentences if has_stats else "N/A",
                    "候选数": candidates if has_stats else "N/A",
                    "final pass": candidate_final.get("pass", 0) if has_stats else "—",
                    "final fail": candidate_final.get("fail", 0) if has_stats else "—",
                    "final skip": candidate_final.get("skip", 0) if has_stats else "—",
                    "pass率": _ratio_text(candidate_final.get("pass", 0), candidates, unavailable="N/A")
                    if has_stats
                    else "N/A",
                    "fail率": _ratio_text(candidate_final.get("fail", 0), candidates, unavailable="N/A")
                    if has_stats
                    else "N/A",
                    "skip率": _ratio_text(candidate_final.get("skip", 0), candidates, unavailable="N/A")
                    if has_stats
                    else "N/A",
                    "eligible候选": eligible.get("candidates", 0) if has_stats else "N/A",
                    "eligible候选率": _ratio_text(
                        eligible.get("candidates", 0), candidates, unavailable="N/A"
                    )
                    if has_stats
                    else "N/A",
                    "eligible句": eligible.get("sentences", 0) if has_stats else "N/A",
                    "eligible句率": _ratio_text(
                        eligible.get("sentences", 0), sentences, unavailable="N/A"
                    )
                    if has_stats
                    else "N/A",
                }
            )
    if word_rows:
        lines.extend(
            _md_table(
                [
                    "词",
                    "词状态",
                    "文件标签",
                    "含词句数",
                    "候选数",
                    "final pass",
                    "final fail",
                    "final skip",
                    "pass率",
                    "fail率",
                    "skip率",
                    "eligible候选",
                    "eligible候选率",
                    "eligible句",
                    "eligible句率",
                ],
                word_rows,
                ["---", "---", "---"] + ["---:"] * 12,
            )
        )
    else:
        lines.append("N/A（没有可统计的逐词候选）")

    if word_rows:
        lines.extend(
            [
                "",
                "### 逐词句级 final（分母=含该词句数）",
                "",
                "- **这张表看什么**：每个词所在的句子按句级 final 三态统计 pass/fail/skip 计数与占比；同一句同词多次出现只算一句。",
                "",
            ]
        )
        word_sentence_rows = []
        for word in word_union:
            for index, item in enumerate(files):
                block = _word_stats(item, word)
                has_stats = isinstance(item.stats, dict)
                sentences = int(block.get("sentences") or 0)
                sentence_final = block.get("sentence_final") or {}
                status = _word_status(base, item, word, index)
                word_sentence_rows.append(
                    {
                        "词": word,
                        "词状态": status,
                        "文件标签": item.label,
                        "含词句数": sentences if has_stats else "N/A",
                        "句final pass": sentence_final.get("pass", 0) if has_stats else "—",
                        "句final fail": sentence_final.get("fail", 0) if has_stats else "—",
                        "句final skip": sentence_final.get("skip", 0) if has_stats else "—",
                        "句final pass率": _pct_text(
                            int(sentence_final.get("pass", 0)), sentences
                        )
                        if has_stats
                        else "N/A",
                        "句final fail率": _pct_text(
                            int(sentence_final.get("fail", 0)), sentences
                        )
                        if has_stats
                        else "N/A",
                        "句final skip率": _pct_text(
                            int(sentence_final.get("skip", 0)), sentences
                        )
                        if has_stats
                        else "N/A",
                    }
                )
        lines.extend(
            _md_table(
                [
                    "词",
                    "词状态",
                    "文件标签",
                    "含词句数",
                    "句final pass",
                    "句final fail",
                    "句final skip",
                    "句final pass率",
                    "句final fail率",
                    "句final skip率",
                ],
                word_sentence_rows,
                ["---", "---", "---"] + ["---:"] * 7,
            )
        )

        lines.extend(
            [
                "",
                "### 逐词阶段状态（分母=该词候选数）",
                "",
                "- **这张表看什么**：每个词在 role_extract / lexeme_check / screening 的 pass/fail/skip/N/A 计数与占比；缺失阶段证据记 N/A。",
                "",
            ]
        )
        word_stage_rows = []
        for word in word_union:
            for index, item in enumerate(files):
                block = _word_stats(item, word)
                has_stats = isinstance(item.stats, dict)
                candidates = int(block.get("candidates") or 0)
                status = _word_status(base, item, word, index)
                stages = block.get("stages") or {}
                for name in ("role_extract", "lexeme_check", "screening"):
                    stage = stages.get(name) or {}
                    word_stage_rows.append(
                        {
                            "词": word,
                            "词状态": status,
                            "文件标签": item.label,
                            "阶段": name,
                            "候选数": candidates if has_stats else "N/A",
                            "pass": stage.get("pass", 0) if has_stats else "—",
                            "fail": stage.get("fail", 0) if has_stats else "—",
                            "skip": stage.get("skip", 0) if has_stats else "—",
                            "N/A": stage.get("na", 0) if has_stats else "—",
                            "pass率": _pct_text(int(stage.get("pass", 0)), candidates)
                            if has_stats
                            else "N/A",
                            "fail率": _pct_text(int(stage.get("fail", 0)), candidates)
                            if has_stats
                            else "N/A",
                            "skip率": _pct_text(int(stage.get("skip", 0)), candidates)
                            if has_stats
                            else "N/A",
                            "N/A率": _pct_text(int(stage.get("na", 0)), candidates)
                            if has_stats
                            else "N/A",
                        }
                    )
        lines.extend(
            _md_table(
                [
                    "词",
                    "词状态",
                    "文件标签",
                    "阶段",
                    "候选数",
                    "pass",
                    "fail",
                    "skip",
                    "N/A",
                    "pass率",
                    "fail率",
                    "skip率",
                    "N/A率",
                ],
                word_stage_rows,
                ["---", "---", "---", "---"] + ["---:"] * 9,
            )
        )

        lines.extend(
            [
                "",
                "### 逐词 screening 字段（分母=该词候选数）",
                "",
                "- **这张表看什么**：每个词的 grammar_semantic / extractable true/false/unknown 计数与占比；grammar_semantic 为语法+语义合并值；null/缺失记 unknown。",
                "",
            ]
        )
        word_field_rows = []
        for word in word_union:
            for index, item in enumerate(files):
                block = _word_stats(item, word)
                has_stats = isinstance(item.stats, dict)
                candidates = int(block.get("candidates") or 0)
                status = _word_status(base, item, word, index)
                fields = block.get("screening_fields") or {}
                for name in ("grammar_semantic", "extractable"):
                    values = fields.get(name) or {}
                    word_field_rows.append(
                        {
                            "词": word,
                            "词状态": status,
                            "文件标签": item.label,
                            "字段": name,
                            "候选数": candidates if has_stats else "N/A",
                            "true": values.get("true", 0) if has_stats else "—",
                            "false": values.get("false", 0) if has_stats else "—",
                            "unknown": values.get("unknown", 0) if has_stats else "—",
                            "true率": _pct_text(int(values.get("true", 0)), candidates)
                            if has_stats
                            else "N/A",
                            "false率": _pct_text(int(values.get("false", 0)), candidates)
                            if has_stats
                            else "N/A",
                            "unknown率": _pct_text(int(values.get("unknown", 0)), candidates)
                            if has_stats
                            else "N/A",
                        }
                    )
        lines.extend(
            _md_table(
                [
                    "词",
                    "词状态",
                    "文件标签",
                    "字段",
                    "候选数",
                    "true",
                    "false",
                    "unknown",
                    "true率",
                    "false率",
                    "unknown率",
                ],
                word_field_rows,
                ["---", "---", "---", "---"] + ["---:"] * 7,
            )
        )
    return lines
