# analyze_tools

供人工审查的离线分析工具，不在自动合成工作流中，不调用 LLM，不修改输入结果。
以下命令从仓库根目录执行，使用项目 Python 环境。除 `stanza_analysis` 与
`spacy_analysis` 会分别加载本地 Stanza / spaCy 句法模型（默认
`config.STANZA_MODEL_DIR` / `config.SPACY_MODEL_DIR`，即项目内
`stanza_models/` / `spacy_models/`）外，其余板块只使用 Python 标准库。
`stanza_analysis` 默认输出到 `analyze_results/grammar_analysis/<时间戳>/`，
`spacy_analysis` 默认输出到 `analyze_results/spacy_analysis/<时间戳>/`，
其他板块也沿用各自的 `analyze_results/`。

## 目录与入口

| 输入结果 | CSV 导出 | 多结果比较 |
| --- | --- | --- |
| extract 原句 | [`extract/export_extract_verdicts_csv.py`](extract/export_extract_verdicts_csv.py) | [`extract/compare_extract_verdicts.py`](extract/compare_extract_verdicts.py) |
| replace 句对 | [`replace/export_replace_pairs_csv.py`](replace/export_replace_pairs_csv.py) | [`replace/compare_replace_pairs.py`](replace/compare_replace_pairs.py) |
| annotate 正式图结果 | [`annotate/export_annotate_results_csv.py`](annotate/export_annotate_results_csv.py) | [`annotate/compare_annotate_results.py`](annotate/compare_annotate_results.py) |
| evaluate 逐条明细 | [`evaluate/export_evaluate_details_csv.py`](evaluate/export_evaluate_details_csv.py) | [`evaluate/summarize_evaluate_metrics.py`](evaluate/summarize_evaluate_metrics.py)、[`evaluate/compare_evaluate_details.py`](evaluate/compare_evaluate_details.py)、[`evaluate/compare_evaluate_annotate.py`](evaluate/compare_evaluate_annotate.py) |

原来的 `export_screening_verdicts_csv.py`、`compare_screening_verdicts.py` 已**保留实现、迁移并改名**至 `extract/`，旧路径不再提供入口，请更新已有命令。

- **stanza_analysis**：用本地 Stanza 中文模型做分词、词性标注与依存句法分析，输入单句或逐行文本，输出文本、JSONL、CSV 逐词表和 SVG 依存树/统计图；默认写入 `analyze_results/grammar_analysis/<时间戳>/`，固定 CPU 推理。详见 [stanza_analysis 说明](stanza_analysis/README.md)。
- **spacy_analysis**：用本地 spaCy 模型（默认 `zh_core_web_sm`）做分词、词性、lemma 与依存句法分析，输出格式与 Stanza 工具对齐；按 `doc.sents` 分句，`HEAD` 转为句内 1 基编号；默认根目录为 `analyze_results/spacy_analysis/<时间戳>/`，固定 CPU 推理。模型由根目录 `download_spacy_models.py` 下载；分析工具的 `--download-model` 作为兼容入口委托 `syntax_backend.model_downloads.ensure_spacy_model`。常规分析只读本地模型、不联网。详见 [spacy_analysis 说明](spacy_analysis/README.md)。
- **extract**：一行一个三态逐词判定（true/false/unknown），按原句/关注词/字符偏移/重复序号对齐；详见 [extract 说明](extract/README.md)。
- **replace**：一行一个句对，A/B 字段并列；只读 `pair_screening`，按唯一 `candidate_key` 对齐；详见 [replace 说明](replace/README.md)。
- **annotate**：比较 `--model` 单模型结果与 `--models` 投票结果（含各模型 `.models/*.jsonl`），按 `candidate_key` 对齐，主比最终结论标签；投票结果取 `voting.winner_label`，不把代表模型继承的 `judgement.same_meaning` 当共识。新导出器把单模型/投票结果拍平成逐条审查 CSV；比较器仍只接受 JSONL。详见 [annotate 说明](annotate/README.md)。
- **evaluate**：分析 `python -m evaluate` 的 `.details.jsonl`。`summarize_evaluate_metrics.py` 统计每个模型、每个参考标签的 P/R/F1，以及有向替换词对的总体/`same`/`different` 正确率；`compare_evaluate_details.py` 比多份 details；`compare_evaluate_annotate.py` 再把 details 的 `prediction` 与 annotate 总结果、`voting.ballots` 各模型票分别对账。身份优先用 `line_no + candidate`，缺 candidate 时退回 `id`；缺票与弃权分开统计；导出器把 details 拍平成逐条审查 CSV，汇总/比较器仍只接受 JSONL。详见 [evaluate 说明](evaluate/README.md)。
- 各类工具不能互换。extract 工具会拒绝句对 JSONL；旧脚本错误导出的 replace 逐词 CSV 无法恢复 B 侧信息，须从 replace JSONL 重新导出。
- extract 自动发现仍沿用旧目录规则，可能选到旧数据；replace、annotate 与 evaluate 不自动发现。**推荐始终显式指定输入文件。**
- extract、replace、annotate、evaluate 四个 CSV 导出器都支持 `--limit X`：只导出前 X 条非空输入记录，`0` 只写表头；达到上限后不再解析或处理后续行，限额之外的一致性与格式校验不会执行。需要全量校验时不要加 `--limit`。

## 快速使用

```bash
# extract 方位词原句
python analyze_tools/extract/export_extract_verdicts_csv.py results/location_corpus.jsonl

# replace：一行一个句对，默认输出 results/location_pairs.replace_pairs.csv
python analyze_tools/replace/export_replace_pairs_csv.py results/location_pairs.jsonl --limit 100

# annotate：单模型/投票结果拍平成逐条审查 CSV（--limit 只导出前 N 条记录）
python analyze_tools/annotate/export_annotate_results_csv.py run_a.jsonl --limit 100

# evaluate：details 拍平成逐条审查 CSV
python analyze_tools/evaluate/export_evaluate_details_csv.py model-a.details.jsonl --limit 100

# evaluate：分类指标 + 替换词对正确率
python analyze_tools/evaluate/summarize_evaluate_metrics.py \
    model-a_step0_20261123.details.jsonl

# replace：比较两次结果（输出目录必须尚不存在）
python analyze_tools/replace/compare_replace_pairs.py run_a.jsonl run_b.jsonl --output-dir analyze_results/replace_comparison

# annotate：比较单模型 / 投票结果（可与各模型 .models/*.jsonl 混比）
python analyze_tools/annotate/compare_annotate_results.py run_a.jsonl run_b.jsonl --output-dir analyze_results/annotate_comparison

# evaluate：多份 details 一致性
python analyze_tools/evaluate/compare_evaluate_details.py \
    a.details.jsonl b.details.jsonl --output-dir analyze_results/evaluate_details_check

# evaluate：details vs annotate 总结果 / voting 各模型票
python analyze_tools/evaluate/compare_evaluate_annotate.py \
    a.details.jsonl --annotate vote.jsonl --output-dir analyze_results/evaluate_annotate_check

# stanza：先下载中文模型（默认 CPU），再分析单句或逐行文本
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model
# 索引过期/损坏时显式刷新 resources.json（需配合 --download-model）
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model --refresh-resources --lang zh-hans
python analyze_tools/stanza_analysis/analyze_stanza.py --sentence "他从屋里走出来。"
python analyze_tools/stanza_analysis/analyze_stanza.py --input-file sentences.txt

# spacy：先用根目录统一下载模型，再分析单句或逐行文本
python download_spacy_models.py
python analyze_tools/spacy_analysis/analyze_spacy.py --sentence "他从屋里走出来。"
python analyze_tools/spacy_analysis/analyze_spacy.py --input-file sentences.txt
# 下载入口也可走分析工具（委托共享实现）；--version/--wheel/--force 仅用于下载
python analyze_tools/spacy_analysis/analyze_spacy.py --download-model --model zh_core_web_sm
```

## 测试

```bash
python -m unittest discover -s tests -p "test_compare_screening_verdicts.py" -v
python -m unittest discover -s tests -p "test_export_screening_verdicts_csv.py" -v
python -m unittest discover -s tests -p "test_export_replace_pairs_csv.py" -v
python -m unittest discover -s tests -p "test_export_annotate_results_csv.py" -v
python -m unittest discover -s tests -p "test_export_evaluate_details_csv.py" -v
python -m unittest discover -s tests -p "test_summarize_evaluate_metrics.py" -v
python -m unittest discover -s tests -p "test_stanza_analysis.py" -v
python -m unittest discover -s tests -p "test_spacy_analysis.py" -v
```

专项测试放在 `tests/`，只用临时文件和离线构造语料，不依赖实际大结果文件或模型配置。
该目录沿用仓库现有 `.gitignore` 规则，默认不入库。
