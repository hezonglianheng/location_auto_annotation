#!/usr/bin/env python3
# encoding: utf8
"""evaluate 指标汇总 Markdown 报告与各表格行生成。"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

PER_LABEL_FILENAME = "per_label_metrics.csv"
PAIR_FILENAME = "replacement_pair_accuracy.csv"

if __package__:
    from . import _common as common
    from .evaluate_metrics_models import (
        CountStats,
        RunStats,
        _metric_text,
        _rate_text,
        _route_text,
    )
else:
    import _common as common  # type: ignore
    from evaluate_metrics_models import (  # type: ignore
        CountStats,
        RunStats,
        _metric_text,
        _rate_text,
        _route_text,
    )

def _run_overview_rows(runs: Iterable[RunStats]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for run in runs:
        metrics = run.metrics
        rows.append(
            [
                f"{run.index:02d}",
                run.display_name,
                run.path,
                _route_text(run.details),
                run.total_records,
                run.scorable,
                run.unscorable,
                metrics["success"],
                metrics["failed"],
                common.agreement_text(metrics["success"], metrics["total"]),
                common.distribution(run.details.reference_counts),
                common.distribution(run.details.error_counts),
            ]
        )
    return rows


def _overall_rows(runs: Iterable[RunStats]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for run in runs:
        metrics = run.metrics
        rows.append(
            [
                f"{run.index:02d}",
                run.display_name,
                metrics["total"],
                metrics["success"],
                metrics["failed"],
                metrics["correct"],
                run.wrong,
                common.agreement_text(metrics["correct"], metrics["total"]),
                common.agreement_text(metrics["correct"], metrics["success"]),
                common.agreement_text(metrics["success"], metrics["total"]),
                _rate_text(metrics["macro_f1"]),
                _rate_text(metrics["weighted_f1"]),
            ]
        )
    return rows


def _per_label_rows(runs: Iterable[RunStats]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for run in runs:
        metrics = run.metrics
        for label in common.BINARY_LABELS:
            item = metrics["per_label"][label]
            failed = metrics["failed_by_reference"][label]
            rows.append(
                [
                    f"{run.index:02d}",
                    run.display_name,
                    label,
                    item["support"],
                    item["predicted"],
                    item["true_positive"],
                    item["false_positive"],
                    item["false_negative"],
                    failed,
                    _metric_text(
                        item["precision"],
                        item["true_positive"],
                        item["true_positive"] + item["false_positive"],
                    ),
                    _metric_text(
                        item["recall"],
                        item["true_positive"],
                        item["true_positive"] + item["false_negative"],
                    ),
                    _rate_text(item["f1"]),
                ]
            )
    return rows


def _pair_summary_rows(runs: Iterable[RunStats]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for run in runs:
        rows.append(
            [
                f"{run.index:02d}",
                run.display_name,
                run.pair_count,
                run.pair_total,
                run.pair_correct,
                run.pair_wrong,
                run.pair_failed,
                common.agreement_text(run.pair_correct, run.pair_total),
                common.agreement_text(run.pair_correct, run.pair_success),
                common.agreement_text(run.pair_success, run.pair_total),
                _rate_text(run.pair_macro_accuracy),
            ]
        )
    return rows


def _pair_names(
    runs: list[RunStats], label: str | None = None
) -> list[tuple[str, str]]:
    totals: Counter[tuple[str, str]] = Counter()
    for run in runs:
        for key, item in run.pairs.items():
            if label is None:
                count = item.total
            else:
                sub = item.by_label.get(label)
                count = sub.total if sub is not None else 0
            if count:
                totals[key] += count
    return sorted(
        totals,
        key=lambda key: (-totals[key], key[0], key[1]),
    )


def _pair_matrix_rows(
    runs: list[RunStats],
    pair_names: list[tuple[str, str]],
    label: str | None = None,
) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for word, replacement in pair_names:
        cells: list[Any] = [word, replacement]
        for run in runs:
            item = run.pairs.get((word, replacement))
            stats = None
            if item is not None:
                stats = item.overall if label is None else item.by_label.get(label)
            if stats is None:
                cells.append("N/A (0/0)")
            else:
                text = common.agreement_text(stats.correct, stats.total)
                if stats.failed:
                    text += f"；失败 {stats.failed}"
                cells.append(text)
        rows.append(cells)
    return rows


def _pair_label_summary(
    run: RunStats, label: str
) -> tuple[int, CountStats]:
    """汇总一份运行中某个参考标签下的词对统计。"""
    pair_count = 0
    aggregate = CountStats()
    for item in run.pairs.values():
        sub = item.by_label.get(label)
        if sub is None:
            continue
        pair_count += 1
        aggregate.merge(sub)
    return pair_count, aggregate


def _pair_label_summary_rows(runs: Iterable[RunStats]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for run in runs:
        for label in common.BINARY_LABELS:
            pair_count, aggregate = _pair_label_summary(run, label)
            rows.append(
                [
                    f"{run.index:02d}",
                    run.display_name,
                    label,
                    pair_count,
                    aggregate.total,
                    aggregate.correct,
                    aggregate.wrong,
                    aggregate.failed,
                    common.agreement_text(aggregate.correct, aggregate.total),
                    common.agreement_text(aggregate.correct, aggregate.success),
                    common.agreement_text(aggregate.success, aggregate.total),
                ]
            )
    return rows


def _failure_rows(runs: Iterable[RunStats]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for run in runs:
        rows.append(
            [
                f"{run.index:02d}",
                run.display_name,
                run.scorable,
                run.unscorable,
                run.no_pair_a,
                run.no_pair_b,
                run.no_pair_both,
                common.distribution(run.details.error_counts),
            ]
        )
    return rows
def format_summary(runs: list[RunStats]) -> str:
    pair_names = _pair_names(runs)
    pair_same_names = _pair_names(runs, "same")
    pair_different_names = _pair_names(runs, "different")
    lines = [
        "# evaluate 分类指标与替换词对正确率报告",
        "",
        "这份报告用来统计**多份「评测明细（evaluate `.details.jsonl`）」**中，"
        "模型与参考标签 `same` / `different` 的一致情况，以及**每个有向替换词对**"
        "的答对情况。它只读 details 和同名 JSON 报告，不调用模型、不改写结果。",
        "",
        "> 参考标签来自 `annotate` 的既有标注/投票，不是人工金标准；"
        "本报告衡量的是**与参考标注的一致率**。如果被测模型参与过参考标注或投票，"
        "指标可能偏乐观。",
        "",
        "## 一分钟看懂这份报告",
        "",
        "### 1. 推荐阅读顺序",
        "",
        "1. 先看 **「输入文件概览」**：确认每份 details 的模型、route、记录数、"
        "可评分/无法评分数量，以及无结论原因。",
        "2. 再看 **「总体指标」**：看准确率、成功项准确率、覆盖率和 `macro_f1`，"
        "并确认失败样本没有把结果抬高。",
        "3. 再看 **「same / different 分类指标」**：逐类看 `support`、`predicted`、"
        "`TP/FP/FN` 和 P/R/F1，判断短板在 `same` 还是 `different`。",
        "4. 最后看 **「替换词对正确率」**：先看总体，再看参考标签 `same` / "
        "`different` 的拆分，定位哪些 `原词 → 替换词` 词对在哪种参考情况下更容易判错。"
        "完整的逐词对总体/分标签计数在同目录 CSV 里。",
        "",
        "### 2. 看数字前先避开这 4 个坑",
        "",
        "- **失败样本按“没答对”计分**：`prediction=null` 会计入 `total`、`failed`、"
        "对应参考类的 `support` 和 `false_negative`，不会从分母里消失。"
        "因此 `accuracy` 与 `accuracy_on_success` 可能差很多。",
        "- **主正确率的分母是全部可评分样本**：`主正确率 = 正确 / 总数`；"
        "`成功项正确率 = 正确 / 成功数`；`覆盖率 = 成功数 / 总数`。"
        "比较模型时不要只看成功项正确率而忽略覆盖率。",
        "- **替换词对是有向的**：`上 → 下` 与 `下 → 上` 分开统计；"
        "同一有向词对即使来自不同 `candidate.group` / `source` 也会合并。",
        "- **每份 details 独立统计**：本报告不跨文件合并同一模型的不同批次或 rerun；"
        "多份文件会分别列出。",
        "",
        "## 白话名词对照表",
        "",
    ]
    lines.extend(
        common._table(
            ["报告里的说法", "对应的代码/原字段", "大白话解释"],
            [
                [
                    "参考标签",
                    "details 的 `reference`",
                    "`same` / `different`；本脚本只统计这两种可评分标签。",
                ],
                [
                    "预测标签",
                    "details 的 `prediction`",
                    "模型给出的 `same` / `different`；`null` 表示没有形成有效结论。",
                ],
                [
                    "可评分 / 无法评分",
                    "`reference` 是否为 `same` / `different`",
                    "rerun 占位记录或普通记录中缺失/`null`/非法的 reference "
                    "记为无法评分，不进入 support、分类指标或词对正确率。",
                ],
                [
                    "替换词对",
                    "`focus_word.word → focus_word_b.word`",
                    "有向的“原词 → 替换词”；两侧关注词不齐时单独计为缺词对。",
                ],
                [
                    "词对的 same / different 拆分",
                    "`reference` 分组",
                    "同一词对按参考答案是 `same` 还是 `different` 分别统计，"
                    "不是按模型预测分组。",
                ],
                [
                    "主正确率",
                    "`correct / total`",
                    "失败也算没答对，分母包含全部可评分样本。",
                ],
                [
                    "成功项正确率",
                    "`correct / success`",
                    "只在模型真正给出预测的样本里计算。",
                ],
                [
                    "覆盖率",
                    "`success / total`",
                    "模型成功给出预测的比例。",
                ],
                [
                    "macro F1",
                    "`same` 与 `different` 两个 F1 的简单平均",
                    "两类等权；数据不平衡时比单看准确率更能暴露短板。",
                ],
                [
                    "weighted F1",
                    "按各类 support 加权的 F1",
                    "样本多的类别权重更大。",
                ],
            ],
        )
    )
    lines.extend(
        [
            "",
            "## 输入文件概览",
            "",
            "- **这张表看什么**：确认每份 details 属于哪个模型、跑的是哪条 route，"
            "以及记录数、可评分数量和失败原因分布。",
            "- **怎么读**：`记录数 = 可评分 + 无法评分`；"
            "`无结论原因` 里如果 `timeout` / `model_error` 很多，应先补跑再比较。",
            "",
        ]
    )
    lines.extend(
        common._table(
            [
                "编号",
                "模型/运行",
                "文件路径",
                "评测路径 (route)",
                "记录数",
                "可评分",
                "无法评分",
                "成功",
                "失败",
                "覆盖率",
                "参考标签分布",
                "无结论原因",
            ],
            _run_overview_rows(runs),
        )
    )
    lines.extend(
        [
            "",
            "## 总体指标",
            "",
            "- **这张表看什么**：每份 details 的整体成绩。",
            "- **怎么读**：`准确率 = 正确 / 可评分数`，失败算没答对；"
            "`成功项准确率 = 正确 / 成功数`；`覆盖率 = 成功数 / 可评分数`。"
            "`错误 = 成功数 - 正确数`，满足 `可评分数 = 正确 + 错误 + 失败`。",
            "",
        ]
    )
    lines.extend(
        common._table(
            [
                "编号",
                "模型/运行",
                "可评分数",
                "成功",
                "失败",
                "正确",
                "错误",
                "准确率",
                "成功项准确率",
                "覆盖率",
                "macro F1",
                "weighted F1",
            ],
            _overall_rows(runs),
        )
    )
    lines.extend(
        [
            "",
            "## same / different 分类指标",
            "",
            "- **这张表看什么**：每个参考类别的单类精确率、召回率和 F1，"
            "以及对应的计数来源。",
            "- **怎么读**：`support` 是该类真实样本数；`predicted` 是模型预测为该类的次数；"
            "`TP/FP/FN` 是判卷四格的计数；`失败` 是该类里没有形成有效预测的条数。"
            "零分母时 P/R 在 `evaluate.metrics` 里按 `0.0` 存储，表中写成 "
            "`0.00% (0/0)`；F1 同样按 `0.0` 存储并显示为 `0.00%`。",
            "",
        ]
    )
    lines.extend(
        common._table(
            [
                "编号",
                "模型/运行",
                "参考标签",
                "support",
                "predicted",
                "TP",
                "FP",
                "FN",
                "失败",
                "精确率",
                "召回率",
                "F1",
            ],
            _per_label_rows(runs),
        )
    )
    lines.extend(
        [
            "",
            "## 替换词对正确率",
            "",
            "- **这张表看什么**：按**有向替换词对**（`原词 → 替换词`）统计答对比例，"
            "并按参考标签 `same` / `different` 再拆一层，用于定位哪些词对在哪种"
            "参考情况下更容易出错。",
            "- **怎么读**：`主正确率 = 正确 / 样本数`，失败计入样本数但不算正确；"
            "`成功项正确率 = 正确 / 成功数`；`覆盖率 = 成功数 / 样本数`。"
            "`same` / `different` 是按**参考答案**分组，不是按模型预测分组。"
            "矩阵单元格是 `正确率 (正确/样本数)`，有失败时额外标注失败数；"
            "完整的逐词对总体/分标签计数见同目录 `replacement_pair_accuracy.csv`。",
            "",
            "### 按模型汇总（总体）",
            "",
        ]
    )
    lines.extend(
        common._table(
            [
                "编号",
                "模型/运行",
                "词对数",
                "样本数",
                "正确",
                "错误",
                "失败",
                "主正确率",
                "成功项正确率",
                "覆盖率",
                "平均词对正确率 (macro)",
            ],
            _pair_summary_rows(runs),
        )
    )
    lines.extend(
        [
            "",
            "### 按参考标签汇总",
            "",
            "- **这张表看什么**：把每个模型的词对样本按参考标签 `same` / `different` 拆开，"
            "看两类样本上的词对正确率是否均衡。",
            "- **怎么读**：`词对数` 是该标签下至少有一条样本的有向词对数；"
            "其余计数和正确率口径与总体表一致。",
            "",
        ]
    )
    lines.extend(
        common._table(
            [
                "编号",
                "模型/运行",
                "参考标签",
                "词对数",
                "样本数",
                "正确",
                "错误",
                "失败",
                "主正确率",
                "成功项正确率",
                "覆盖率",
            ],
            _pair_label_summary_rows(runs),
        )
    )
    lines.extend(
        [
            "",
            "### 替换词对明细矩阵（总体）",
            "",
            "- **怎么读**：行是一个有向词对，列是一份 details；"
            "单元格为 `正确率 (正确/样本数)`，`N/A (0/0)` 表示该运行没有这个词对。",
            "- **排序**：按所有运行的样本总数从多到少排列，便于先看高频词对。",
            "",
        ]
    )
    if pair_names:
        lines.extend(
            common._table(
                ["原词", "替换词", *[run.display_name for run in runs]],
                _pair_matrix_rows(runs, pair_names),
            )
        )
    else:
        lines.append("没有可统计的替换词对。")
    for label, label_names in (
        ("same", pair_same_names),
        ("different", pair_different_names),
    ):
        lines.extend(
            [
                "",
                f"### 仅参考 {label} 的替换词对矩阵",
                "",
                f"- **怎么读**：只统计参考标签为 `{label}` 的样本；"
                "单元格为 `正确率 (正确/样本数)`，`N/A (0/0)` 表示该运行在该标签下"
                "没有这个词对。",
                "",
            ]
        )
        if label_names:
            lines.extend(
                common._table(
                    ["原词", "替换词", *[run.display_name for run in runs]],
                    _pair_matrix_rows(runs, label_names, label),
                )
            )
        else:
            lines.append(f"没有参考标签为 `{label}` 的可统计替换词对。")
    lines.extend(
        [
            "",
            "## 失败与不可评分",
            "",
            "- **这张表看什么**：把不能进入指标分母的记录单独列出来，"
            "避免把“没判出来”误认为“判错”。",
            "- **怎么读**：`无法评分` 主要是 rerun 占位或缺失/非法参考标签；"
            "`缺原词` / `缺替换词` / `两侧都缺` 是替换词对两侧关注词不齐的情况。"
            "它们仍可能进入整体分类指标（只要参考标签存在），只是不进入词对统计。",
            "",
        ]
    )
    lines.extend(
        common._table(
            [
                "编号",
                "模型/运行",
                "可评分",
                "无法评分",
                "缺原词",
                "缺替换词",
                "两侧都缺",
                "无结论原因",
            ],
            _failure_rows(runs),
        )
    )
    lines.extend(
        [
            "",
            "## 口径与限制",
            "",
            "- **统计源是 details**：分类指标按 `(reference, prediction)` 重新计算，"
            "不使用 details 里可能陈旧的 `correct` 字段；同名 JSON 报告只用于识别模型名"
            "和交叉核对。",
            "- **模型名来源**：单文件显式 `--model` 优先；未提供时读同名 JSON 的"
            " `model.config_key`，再退回标准文件名 `_step<N>_` 前缀。"
            "显式模型名与同名报告冲突会报错；同名报告损坏或无法读取只警告并继续回退。"
            "details 本身不记录模型名。",
            "- **失败口径与 `evaluate.metrics` 一致**：失败样本计入 `total` 和对应类别的"
            " `support` / `false_negative`，因此不会被“只算成功项”抬高。",
            "- **不跨文件合并**：同一模型的多份 details（例如原始运行和 rerun）分别统计；"
            "需要合计时请先明确合并口径，避免把不同 route 或不同样本混在一起。",
            "- **替换词对不含 group/source**：`candidate.group` / `source` 是替换规则来源，"
            "同一有向词对跨来源合并；`上→下` 与 `下→上` 不合并。",
            "",
            "## 输出文件",
            "",
            "```text",
            "summary.md",
            f"{PER_LABEL_FILENAME}",
            f"{PAIR_FILENAME}",
            "```",
            "",
            f"- `{PER_LABEL_FILENAME}`：每个模型、每个参考标签一行，包含 support / "
            "predicted / TP / FP / FN / 失败数，以及 P/R/F1 的原始比率和百分比。",
            f"- `{PAIR_FILENAME}`：每个模型、每个有向替换词对一行，包含总体样本数 / "
            "成功数 / 失败数 / 正确数 / 错误数，以及主正确率、成功项正确率和覆盖率；"
            "同一行另有 `same_*` / `different_*` 列，给出按参考标签拆分的同样计数和比率"
            "（数值 + 百分比）。",
            "",
        ]
    )

    warnings = [
        f"- {run.display_name}：{run.report_warning}"
        for run in runs
        if run.report_warning
    ]
    if warnings:
        lines.extend(
            [
                "## 同名报告警告",
                "",
                "以下运行的同名 JSON 报告存在读取或核对问题。"
                "本报告仍以 details 为准；请确认报告是否损坏/无法读取/过期，"
                "以及 details 是否被截断或修改。",
                "",
                *warnings,
                "",
            ]
        )
    return "\n".join(lines)
