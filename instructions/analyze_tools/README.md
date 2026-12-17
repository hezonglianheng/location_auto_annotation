[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航)

# analyze_tools 离线分析工具箱

`analyze_tools/` 是给**人工审查和结果对账**准备的离线工具箱。它不在自动合成工作流里，不调用 LLM，也不会改动你的输入文件——可以把它理解成流水线旁边的“体检中心”：流水线产出的 JSONL 是体检报告，这些脚本负责把报告摊开、对照和画图。

除 `stanza_analysis` 与 `spacy_analysis` 会加载本地句法模型外，其余工具只使用 Python 标准库、只读输入。下面所有命令都从**仓库根目录**执行。

> 相关核心模块说明：[extract](../extract/README.md) · [replace](../replace/README.md) · [annotate](../annotate/README.md) · [evaluate](../evaluate/README.md)  
> 模型下载手册：[模型下载与本地服务](../utils/download/README.md)

## 工具地图：先找对自己的“听诊器”

不同阶段的结果格式不同，工具不能串用。先看输入结果属于哪一类：

| 输入结果 | 导出 / 查看 | 比较 / 统计 | 详细说明 |
| --- | --- | --- | --- |
| extract 原句筛选 JSONL | `export_extract_verdicts_csv.py` | `compare_extract_verdicts.py` | [extract 工具说明](extract/README.md) |
| replace 句对 JSONL | `export_replace_pairs_csv.py` | `compare_replace_pairs.py` | [replace 工具说明](replace/README.md) |
| annotate 正式图结果 JSONL | `export_annotate_results_csv.py` | `compare_annotate_results.py` | [annotate 工具说明](annotate/README.md) |
| evaluate 逐条明细 JSONL | `export_evaluate_details_csv.py` | `summarize_evaluate_metrics.py`、`compare_evaluate_details.py`、`compare_evaluate_annotate.py` | [evaluate 工具说明](evaluate/README.md) |
| 中文句子文本 | — | Stanza / spaCy 分词、词性、依存分析 | [Stanza 说明](stanza_analysis/README.md) · [spaCy 说明](spacy_analysis/README.md) |

脚本都很“直白”，直接按路径调用即可；部分脚本也支持 `python -m` 方式。下面按结果类型分组介绍。

### extract：原句筛选结果

- **定位**：分析 `python extract` / `pipeline.py` 产出的原句 JSONL，逐方位词看模型判了 `true` / `false` / `unknown`，以及候选有没有走到准入。
- **入口**：
  - `analyze_tools/extract/export_extract_verdicts_csv.py`：把逐词判定拍平成 CSV，并附两份 summary。
  - `analyze_tools/extract/compare_extract_verdicts.py`：对比两份或多份结果，输出一致率、矩阵、差量与明细。
- **兼容性**：同时支持旧版 `target/reference/verb` 和新版 `figure/ground/event` 角色；检测到 replace 句对（`pair_schema_version` / `pair_screening`）会明确拒绝。
- **注意**：自动发现仍沿用旧目录 `results/extract_result`，可能挑到旧数据，**推荐永远显式写出输入文件**。
- 详见 [extract 工具说明](extract/README.md) 与 [extract 核心模块说明](../extract/README.md)。

### replace：句对改写结果

- **定位**：分析 `python replace` 输出的 `pair_schema_version="1.0"` 句对，A（原句）/ B（改写句）并排看；支持方位词和趋向动词。
- **入口**：
  - `analyze_tools/replace/export_replace_pairs_csv.py`：一行一个句对（一个唯一 `candidate_key`），A/B 字段并列。
  - `analyze_tools/replace/compare_replace_pairs.py`：按 `candidate_key` 对齐多份结果，比较 A/B 判定与句对状态。
- **注意**：不自动发现文件，输入必须显式指定；只读 `pair_screening`，不会继承原句的顶层 `screening` / grounding。旧工具错误导出的逐词 CSV 丢了 B 侧信息，无法恢复，必须从 replace JSONL 重新导出。
- 详见 [replace 工具说明](replace/README.md) 与 [replace 核心模块说明](../replace/README.md)。

### annotate：正式图标注结果

- **定位**：分析正式图 `pair` / `synonym` / `all_in_one` 的 annotate 结果（`schema_version="1.3"`），可比较 `--model` 单模型结果与 `--models` 投票结果，也可把投票旁路保存的各模型 `.models/*.jsonl` 一起拿来混比。
- **入口**：
  - `analyze_tools/annotate/export_annotate_results_csv.py`：拍平成逐条审查 CSV，保留单模型与投票的汇总字段。
  - `analyze_tools/annotate/compare_annotate_results.py`：按 `candidate_key` 对齐，主比**最终结论标签**。
- **关键口径**：投票结果取 `voting.winner_label`；不要把代表模型继承来的 `judgement.same_meaning` 当成投票共识。比较器只接受 JSONL，导出器生成的 CSV 是审查视图，不能回喂给比较器。
- 详见 [annotate 工具说明](annotate/README.md) 与 [annotate 核心模块说明](../annotate/README.md)。

### evaluate：评测明细

- **定位**：分析 `python -m evaluate` 写出的 `<模型>_step<N>_<时间>.details.jsonl`，做分类指标、有向替换词对正确率、多份 details 对账，或与 annotate 总结果 / 投票各模型票对账。
- **入口**：
  - `analyze_tools/evaluate/export_evaluate_details_csv.py`：把 details 拍平成逐条审查 CSV。
  - `analyze_tools/evaluate/summarize_evaluate_metrics.py`：统计每个模型、每个参考标签的 P/R/F1，以及每个有向替换词对（原词 → 替换词）的总体 / `same` / `different` 正确率。
  - `analyze_tools/evaluate/compare_evaluate_details.py`：比较多份 details 的逐条标注一致性。
  - `analyze_tools/evaluate/compare_evaluate_annotate.py`：把 details 的 `prediction` 与 annotate 总结果及 `voting.ballots` 各模型票分别对账。
- **关键口径**：身份优先用 `line_no + candidate`，缺 `candidate` 才退回 `id`；缺票与弃权/无效票分开统计；导出器只写审查 CSV，汇总/比较器仍只吃 JSONL。
- 详见 [evaluate 工具说明](evaluate/README.md) 与 [evaluate 核心模块说明](../evaluate/README.md)。

### 句法分析：Stanza 与 spaCy

- **stanza_analysis**：用本地 Stanza 中文模型做分词、词性、lemma、依存句法分析，输入单句或逐行文本，输出文本报告、JSONL、逐词 CSV、每句 SVG 依存树和全次统计图；默认写入 `analyze_results/grammar_analysis/<时间戳>/`，固定 CPU 推理。
- **spacy_analysis**：用本地 spaCy 模型（默认 `zh_core_web_sm`）做分词、词性、lemma 与依存分析，输出格式与 Stanza 工具对齐；按 `doc.sents` 分句并把 `HEAD` 转为句内 1 基编号；默认写入 `analyze_results/spacy_analysis/<时间戳>/`，固定 CPU 推理。
- **模型怎么来**：两个工具都只读本地模型、常规分析不联网。先用根目录统一下载脚本（`python -m utils.download.download_spacy_models` / `python -m utils.download.download_stanza_models`），或走分析脚本的 `--download-model` 委托入口。详见 [模型下载手册](../utils/download/README.md)、[Stanza 说明](stanza_analysis/README.md)、[spaCy 说明](spacy_analysis/README.md)。

## 输出都写到哪里？

大多数工具“**输入文件旁 + 默认不覆盖**”，比较/汇总类工具则独占创建一个**尚不存在**的输出目录：

| 工具 | 默认输出 |
| --- | --- |
| extract 导出 | 输入 JSONL 旁 `<输入名>.screening_verdicts.csv` + `.summary.json` + `.summary.csv` |
| extract 比较 | `analyze_results/compare_verdicts/<YYYYmmdd_HHMMSS>/` |
| replace 导出 | 输入 JSONL 旁 `<输入名>.replace_pairs.csv` |
| replace 比较 | `analyze_results/compare_replace_pairs/<YYYYmmdd_HHMMSS>/` |
| annotate 导出 | 输入 JSONL 旁 `<输入名>.annotate_results.csv` |
| annotate 比较 | `analyze_results/compare_annotate_results/<YYYYmmdd_HHMMSS>/` |
| evaluate 导出 | 输入详情旁 `<输入名>.evaluate_details.csv` |
| evaluate 指标汇总 | `analyze_results/summarize_evaluate_metrics/<YYYYmmdd_HHMMSS>/` |
| evaluate details 比较 | `analyze_results/compare_evaluate_details/<YYYYmmdd_HHMMSS>/` |
| evaluate vs annotate 比较 | `analyze_results/compare_evaluate_annotate/<YYYYmmdd_HHMMSS>/` |
| Stanza 分析 | `analyze_results/grammar_analysis/<YYYYmmdd_HHMMSS>/` |
| spaCy 分析 | `analyze_results/spacy_analysis/<YYYYmmdd_HHMMSS>/` |

用 `-o/--output-dir` 指定目录时，比较、汇总和句法分析工具都要求目标目录**尚不存在**，避免悄悄覆盖旧结果；导出器用 `-o/--out` 指定文件，加 `--overwrite` 才允许覆盖已有文件。

## 使用前必读的几条“避坑指南”

1. **别让工具串台**：extract、replace、annotate、evaluate 的输入契约不同，传错文件通常会直接报错并给出行号。尤其不要把 annotate 的导出 CSV 传给比较器，也不要把旧 replace 逐词 CSV 当句对结果。
2. **显式指定输入更稳**：只有 extract 工具支持自动发现，而且沿用旧目录规则，可能选到历史数据；其余工具都不自动发现。**推荐命令里始终写出输入路径。**
3. **`--limit` 是“只看前几条”，会跳过后续校验**：四个 CSV 导出器都支持 `--limit X`，只导出前 X 条非空输入记录，`0` 只写表头；达到上限后不再解析或处理后续行，所以限额之外的损坏、重复 key、混合格式等都不会被发现。需要全量校验时不要加 `--limit`。
4. **检查类工具只读输入**：它们只报告一致/差异、生成 CSV 和 `summary.md`，不改写你的原始结果；判定不同也不是执行错误。
5. **输出目录冲突不是小事**：比较/汇总工具不会复用已有目录，`--output-dir` 请换一个新名字。

## 快速上手

```bash
# extract：方位词原句 → 逐词判定 CSV + summary（默认写到输入旁）
python analyze_tools/extract/export_extract_verdicts_csv.py results/location_corpus.jsonl

# extract：比较两份/多份 CSV 或 JSONL，默认写 analyze_results/compare_verdicts/<时间戳>/
python analyze_tools/extract/compare_extract_verdicts.py \
  results/extract_result/location_corpus_with_locative_split_20261031.jsonl \
  results/extract_result/location_corpus_with_locative_split_20261103.jsonl

# replace：一行一个句对，默认输出 results/location_pairs.replace_pairs.csv
python analyze_tools/replace/export_replace_pairs_csv.py results/location_pairs.jsonl --limit 100

# replace：比较两次结果（输出目录必须尚不存在）
python analyze_tools/replace/compare_replace_pairs.py run_a.jsonl run_b.jsonl \
  --output-dir analyze_results/replace_comparison

# annotate：单模型/投票结果拍平成逐条审查 CSV（--limit 只导出前 N 条记录）
python analyze_tools/annotate/export_annotate_results_csv.py run_a.jsonl --limit 100

# annotate：比较单模型 / 投票结果（可与各模型 .models/*.jsonl 混比）
python analyze_tools/annotate/compare_annotate_results.py run_a.jsonl run_b.jsonl \
  --output-dir analyze_results/annotate_comparison

# evaluate：details 拍平成逐条审查 CSV
python analyze_tools/evaluate/export_evaluate_details_csv.py model-a.details.jsonl --limit 100

# evaluate：分类指标 + 有向替换词对正确率
python analyze_tools/evaluate/summarize_evaluate_metrics.py \
  model-a_step0_20261123.details.jsonl

# evaluate：多份 details 一致性
python analyze_tools/evaluate/compare_evaluate_details.py \
  a.details.jsonl b.details.jsonl --output-dir analyze_results/evaluate_details_check

# evaluate：details vs annotate 总结果 / voting 各模型票
python analyze_tools/evaluate/compare_evaluate_annotate.py \
  a.details.jsonl --annotate vote.jsonl --output-dir analyze_results/evaluate_annotate_check

# Stanza：先下载中文模型（默认 CPU），再分析单句或逐行文本
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model
# 索引过期/损坏时显式刷新 resources.json（需配合 --download-model）
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model --refresh-resources --lang zh-hans
python analyze_tools/stanza_analysis/analyze_stanza.py --sentence "他从屋里走出来。"
python analyze_tools/stanza_analysis/analyze_stanza.py --input-file sentences.txt

# spaCy：先用根目录统一下载模型，再分析单句或逐行文本
python -m utils.download.download_spacy_models
python analyze_tools/spacy_analysis/analyze_spacy.py --sentence "他从屋里走出来。"
python analyze_tools/spacy_analysis/analyze_spacy.py --input-file sentences.txt
# 下载入口也可走分析工具（委托共享实现）；--version/--wheel/--force 仅用于下载
python analyze_tools/spacy_analysis/analyze_spacy.py --download-model --model zh_core_web_sm
```

## 自检与回归测试

专项测试集中在 `tests/`，只用临时文件和离线构造语料，不依赖真实大结果文件或已下载模型：

```bash
python -m unittest discover -s tests -p "test_extract_analysis.py" -v
python -m unittest discover -s tests -p "test_replace_analysis.py" -v
python -m unittest discover -s tests -p "test_annotate_analysis.py" -v
python -m unittest discover -s tests -p "test_evaluate_analysis.py" -v
python -m pytest tests/test_candidate_stats.py -q
python -m unittest discover -s tests -p "test_stanza_analysis.py" -v
python -m unittest discover -s tests -p "test_spacy_analysis.py" -v
python -m unittest discover -s tests -p "test_cli_help.py" -v
```
