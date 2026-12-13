# extract 结果分析

本目录的两个脚本只用于 **extract 原句筛选结果**，由原 `analyze_tools/` 下的脚本迁移而来。以下命令均从仓库根目录执行。

**不要用于 replace 句对。** 检测到 `pair_schema_version` 或 `pair_screening` 的 JSONL 会明确报错；
句对请使用 [`../replace/`](../replace/README.md) 下的独立工具。旧版工具曾从句对中导出的逐词 CSV 已丢失替换侧信息，不能补救为句对 CSV，必须从原 replace JSONL 重新导出。

脚本同时支持旧版 `target/reference/verb` 三元组和新版 `figure/ground/event` 角色。旧中文列
`目标物/参照物/动词` 保留为展示兼容列，并分别映射到 `figure/ground/event`；新版 JSONL 不需要
双写旧角色。迁移后仍保留原默认发现路径 `results/extract_result` 与原文件名规则，它们可能选到旧数据，
**建议一律显式指定当前输入路径**。

| 文件 | 用途 |
| --- | --- |
| `compare_extract_verdicts.py` | 对比 2 个或更多 extract 筛选结果，输出原始/严格/句级三层一致率、矩阵和明细 CSV |
| `export_extract_verdicts_csv.py` | 从 extract 结果 JSONL 导出逐方位词判定及可复算严格状态的 CSV，并写 summary |
| `candidate_stats.py` | JSONL/CSV 共用的候选级统计口径：句子/候选、最终三态、阶段、字段三态、准入与逐词统计 |
| `verdict_status.py` | 纯标准库的逐词/整句状态镜像；与生产 `sentence_screening` 有 parity 测试 |
| `grounding_fields.py` | 新旧角色（target/reference/verb ↔ figure/ground/event）与 requirements 的只读归一化 |

---

## 候选级统计口径（candidate_stats.py）

`candidate_stats.py` 是导出与比较共用的纯标准库模块。统计输入**不经过**
consumer_view / `eligible_candidates` 过滤：主文件每条有效记录、每个
`candidates[]` 都进入候选分母，包括 `fail` / `skip` / `error` / `no_llm` /
`limit` 与迁移不完整的候选。

### 字段与分母

| 字段 | 定义 | 分母 |
| --- | --- | --- |
| `overall.sentences` | 有效记录数。JSONL 指每个非空、合法 JSON 对象行；CSV 按 `JSONL行号` 分组，缺行号时按 `(源文件, 原句)` | — |
| `overall.candidates` | 所有记录候选数之和。v3 读取全部 `candidates[]`；旧格式用 `iter_candidate_rows` 的 selected-only 语义并标记 `legacy=true` | — |
| `candidate_final` | 候选最终三态 `pass` / `fail` / `skip` | 候选数 |
| `sentence_final` | 整句最终三态 `pass` / `fail` / `skip` | 句数 |
| `stages` | `role_extract` / `lexeme_check` / `screening` 各自 `pass` / `fail` / `skip` / `na`；`screening` 另含原始六态 | 候选数 |
| `screening_fields` | `grammar_semantic` / `extractable` 的 `true` / `false` / `unknown` | 候选数 |
| `eligible` | 生产准入候选数，以及至少一个 eligible 候选的句数 | 候选数 / 句数 |
| `by_word.<词>` | 同构的候选指标，另加 `sentences`（含该词的句数） | 候选指标用该词候选数；句子指标用含该词句数 |

`by_word` 的同一句同词多次出现只算一句；一句可同时计入多个词。所有逐词候选数之和
等于全局候选数。百分比固定保留两位小数，0 分母写 `N/A`；构造差值时使用未舍入的
`count / denominator`。

### 最终三态（只用于统计，不改变生产准入）

- **candidate final pass**：`role_extract.status=pass` 且
  `lexeme_check.status=pass` 且 `screening.status=pass`，且无 `candidate.error`、
  无 `migration.incomplete`。
- **candidate final fail**：任一阶段 `status=fail`（fail 优先于 pass）。
- **其余 candidate final skip**：`no_llm` / `limit` / `error` / `skip`、前序 skip、
  迁移不完整、工程错误等。
- **sentence final pass**：至少一个 candidate final pass；
  **sentence final fail**：没有 pass 且至少一个 candidate final fail；
  **其余 sentence final skip**。

### legacy 的 N/A 规则

旧格式没有候选阶段证据时，`stages.*.na` 记 N/A，**不伪造成 pass 或 skip**；
`screening_fields.grammar_semantic` 统一走共享契约：新键优先，旧格式把 `grammatical`/`grammar`
与 `semantic`/`spatial_coherent` 按“任一明确 False 即 False、两者都为 True 才 True、其余 None”
合并；`extractable` 口径不变，null/缺失记 unknown。旧格式的 candidate final 由旧逐词严格状态近似
（true→pass、false→fail、其余→skip），并在统计顶层写 `legacy=true`。旧 JSONL 的
选中候选按整句生产准入近似 eligible；旧 CSV 优先读取 `整句准入` 列。旧 CSV 无法
表示没有逐词 verdict 的记录，因此旧格式的句级/候选数与 JSONL 不保证完全一致。

旧 JSONL 的候选块按实际数据选择：优先 `direction_grounding`，其次
`localization_grounding`，都没有时看 `screening.kind` / 顶层 `kind`。因此旧
direction 记录不会被误按 `localization_grounding` 读取而丢掉全部候选；导出、比较和
统计共用 `grounding_fields.grounding_block_key`。

声明 `schema_version="3.0"` 但缺少 `sentence` / `tokens` / `sources` /
`candidates[]` 等必需结构的记录**不会降级成 legacy**：JSONL 统计会调用生产
`extract.records.validate_record`，空 `candidates`、非法 index/状态、pass/fail 与
字段矛盾都会拒绝；错误信息带来源文件和行号。CSV v3 行也会校验六态
`screening_status`、阶段状态枚举，以及 `pass` 必须 `grammar_semantic` 与 `extractable`
全 true / `fail` 至少一个 false（pass/fail 两项均不得为空），并复刻阶段组合：pass/fail/no_llm 要求
role/lex 均为 pass，role=fail 要求 lex=skip，lex=fail 要求 role=pass，role/lex
均 pass 且 screening=skip（无 candidate_error）会拒绝；`candidate_error_stage` 与
`candidate_error_reason` 必须同时为空或同时非空。正常 `migration.incomplete` 记录
只跳过跨阶段组合，不跳过字段一致性。`extract_schema_version="3.0"`（或
`schema_version="3.0"`）的 CSV 行即使 v3 阶段列全空也按 v3 校验，
`candidate_index` 必须是正整数。`screening_fields`、阶段和最终三态的统计分母均为候选数；导出
stdout 与 `summary.md` 的占比固定两位小数，0 分母写 `N/A`。旧整句
`screening.status="skip"` 与生产 `sentence_screening.SCREENING_STATUSES` 一致，保留
为 `skip`，不改写成 `error`。

### 输出结构与 flatten

统计结果是可直接 `json.dumps` 的对象：

```text
{
  "schema": "extract_candidate_stats",
  "schema_version": "2.0",
  "corpus_schema_version": "3.0",
  "format": "jsonl" | "csv",
  "legacy": false,
  "overall": {sentences, candidates, candidate_final, sentence_final,
               stages, screening_fields, eligible},
  "by_word": {"上": {同构字段 + sentences}, ...}
}
```

`flatten_stats(stats)` 生成 long-format 行，固定列为：

```text
scope, word, metric, count, denominator, pct
```

`scope` 为 `overall` 或 `word`；`metric` 形如 `candidate_final.pass`、
`stage.role_extract.skip`、`stage.screening.raw.no_llm`、
`field.grammar_semantic.unknown`、`eligible.sentences`。导出的 `<csv>.summary.csv`
和比较目录的 `file_stats.csv` 都使用这一结构。`STATS_SCHEMA_VERSION` 因
`screening_fields` 由三项变两项已从 `1.0` 升到 `2.0`；自定义解析 summary 的调用方
需同步字段名。

JSONL 统计按记录立即并入 `overall` / `by_word` 桶，不保存逐句或逐候选对象；只有
CSV 输入会保留按 `JSONL行号` / `(源文件, 原句)` 的句分组缓冲。`delta_stats.csv`
与 `word_delta_stats.csv` 的 metric 集合都直接来自 `flatten_stats`，因此整体与逐词
指标集合一致（包含 `stage.*.na`、`stage.screening.raw.skip`、`raw.na` 等）。

---

## compare_extract_verdicts.py

对比多个方位词筛选结果。脚本会把每个输入文件加载一次，对所有文件对做两两比较：

- 每一对文件生成一个逐项明细 **CSV**；
- 另生成一份总体报告 **`summary.md`**，包含每个文件的统计、两两汇总表和一致性矩阵。

### 输入

支持两种同构结果文件，同一次运行中必须全部为同一种格式：

- `*.screening_verdicts.csv`：每行一个逐方位词判定，必须包含 `方位词字符偏移` 列；
- `*.jsonl`：直接从 JSONL 的 `screening.verdicts[]` 和 `localization_grounding.candidates[]` 投影。

CSV 的候选级统计使用 `read_csv_rows` 的字段：`role_status` / `lexeme_status` /
`screening_status` / `candidate_index` 及 `candidate_error_*` /
`migration_incomplete`。这些阶段列缺失时记 `N/A`，不伪造成 pass/skip；候选分组优先
使用 `JSONL行号`，缺行号时使用 `(源文件, 原句)`。

至少需要两个输入；重复文件（包括符号链接指向同一文件）会被拒绝。

不传位置参数时，自动发现 `results/extract_result` 下全部
`location_corpus_with_locative_split_*.screening_verdicts.csv`，按文件名中的日期、再按文件名排序。

### 输出

默认输出到：

```text
analyze_results/compare_verdicts/<YYYYmmdd_HHMMSS>/
```

也可以用 `--output-dir` 指定一个**尚不存在**的目录；已存在会报错，避免覆盖旧结果。

发布优先使用 Linux `renameat2(RENAME_NOREPLACE)` 做一次原子目录重命名，目标已存在（包括空目录和悬空符号链接）会失败。平台或文件系统不支持时，降级为“先占位创建目录、再移动文件、最后移动 `summary.md`”；降级路径若中途被强制终止，可能留下带 `summary.md` 缺失的不完整目录，需要人工清理。

输出示例（三个输入文件）：

```text
<run-dir>/
├── summary.md
├── file_stats.csv
├── delta_stats.csv
├── word_delta_stats.csv
├── 01_20261029__vs__02_20261031.csv
├── 01_20261029__vs__03_20261103.csv
└── 02_20261031__vs__03_20261103.csv
```

`file_stats.csv` 是每个文件的候选级 long-format 统计（`scope/word/metric/count/
denominator/pct`）；`delta_stats.csv` 以第一个文件为基准，逐 **overall** 指标给出
数量差、占比与百分点差（metric 集合来自 `flatten_stats`，包含阶段 N/A、raw skip/na
等完整指标）。`word_delta_stats.csv` 使用同样字段，但 `scope` 固定为 `word`，逐词
输出全部 `by_word` 指标相对基准文件的数量差、占比与百分点差；缺失词的一侧数量为 0、
占比为 `N/A`。三者均为 UTF-8 BOM，字段自解释。

文件名中的 `01_`、`02_` 是本次运行中的输入序号，后面的标签由输入文件名生成。标签只用于本次运行，不承诺跨运行稳定。

#### 两两明细 CSV

每个 pair CSV 的列固定为：

```text
比较结果, 左侧行号, 右侧行号, 源文件, 原句, 方位词, 方位词字符偏移, 重复序号,
左方位词下标, 右方位词下标,
左目标物, 左参照物, 左动词, 右目标物, 右参照物, 右动词,
左判定, 右判定, 左严格状态, 右严格状态, 严格比较结果,
左extractable, 左grammar_semantic,
右extractable, 右grammar_semantic,
左逐词来源, 右逐词来源, 左整句状态, 右整句状态,
三元组是否变化, 左理由, 右理由,
左角色齐全, 左必填角色满足, 右角色齐全, 右必填角色满足,
左schema版本, 右schema版本
```

`比较结果` 只反映原始 extractable 三态；`严格比较结果` 反映严格状态（旧五态 + v3 skip/unknown）。
`左/右extractable`、`左/右grammar_semantic` 写小写 true/false/空串；
`grammar_semantic` 是语法+语义的契约合并值（新键优先，旧 pair 任一 False 即 False，
两者都 True 才 True）。

`目标物/参照物/动词` 是旧展示列，分别取自 `figure/ground/event`；新版的
`event` 允许合法为空，因此“动词”为空不自动等于数据损坏。`左/右角色齐全` 表示三项
角色文本是否都非空；`左/右必填角色满足` 只检查该候选 `requirements` 中为 true 的角色，
空串表示旧 CSV 或没有 candidate、无法确定。

行顺序为：共同相同/不同项（按左侧原始顺序）→ 仅左侧 → 仅右侧。CSV 使用 UTF-8 BOM，便于 Excel 直接打开。

#### summary.md

包含：

1. **输入文件与逐词状态分布**：编号、标签、路径、格式、逐词判定数、完整三元组数、
   角色齐全数、必填满足/不满足/未知数、同词位重复组数，以及原始 true/false/unknown 与
   严格 true/false/error/limit/no_llm/skip/unknown、有效判定与覆盖率；
2. **单文件 v3 统计**：句子数、候选数、句级/候选级最终三态及其占比、三阶段
   pass/fail/skip/N/A 计数与占比、screening 原始六态、字段 true/false/unknown
   计数与占比、eligible 计数与占比；占比分母为句数或候选数；
3. **多文件总体差异**：每个文件相对第一个文件的数量差与百分点差；
4. **逐词差异**：词种并集下各文件的候选数、final pass/fail/skip、eligible 数量与占比，
   并标记新增/消失词；另按 `逐词句级 final`、`逐词阶段状态`、`逐词 screening 字段`
   三张表给出每个词的句级 final、阶段与字段计数/占比；`word_delta_stats.csv` 输出
   逐词相对基准的全部 `by_word` 指标差量与百分点差（含 `sentence_final.*`）；
5. **句级状态与下游准入表**（仅 JSONL）：句数、整句
   true/false/error/limit/no_llm/skip/unknown、准入句数与准入率；
6. **两两对比：词级**：共同、并集、原始一致率、严格一致率、有效共同/有效相同/有效一致率、
   仅左、仅右、三元组变化和明细 CSV 链接；
7. **两两对比：句级**：共同句、句并集、句状态一致率、双方准入、仅左/仅右准入、
   准入重合率；
8. **逐词严格状态转移**（非零）：每一种 `左状态 → 右状态` 的数量及占共同项比例；
9. **五组一致性矩阵**：原始 extractable、严格逐词状态、有效判定、句级状态、下游准入句集；
10. **原始 extractable 重复 base 歧义警告**：只量化原始三态的相同数范围；
    严格状态和句级使用同一套序号配对，存在同样歧义，但本表不量化；
11. **口径说明**。

### 三层口径

1. **原始 extractable 三态**：只比较 `extractable` 的 true/false/unknown。它现在指
   “本类空间场景成立且空间语义自洽”，但仍是单项判定；保留这一层主要用于对照旧报告，
   `extractable=true` 不代表下游可用（还要看 `grammar_semantic`）。
2. **严格逐词状态**：按生产 `verdict_status` 口径，旧数据分为
   `true / false / error / limit / no_llm`；v3 候选另产生 `skip` / `unknown`，共七种。
   `error` 是调用/输出异常或字段不完整，`limit` 是额度未送，`no_llm` 是未启用 LLM；
   它们与 `skip` / `unknown` 各自独立，绝不互算相同。只有 `true` 和 `false` 是有效判定；
   严格 true 要求 `extractable` 与合并后的 `grammar_semantic` 全为 true，且来源不是
   error/limit/no_llm。旧记录先按契约合并 `grammatical` + `semantic`/`spatial_coherent`
   （任一明确 False 即 False，两者都 True 才 True，其余 unknown）。
3. **整句状态与下游准入**（仅 JSONL）：按 `screening_status` 统计整句严格状态
   （v3 含 skip/unknown），并按“true 或 no_llm”比较下游准入句集。CSV 会漏掉
   `verdicts=[]` 的 no_llm 句，所以 CSV 的句级指标记 `N/A（需 JSONL）`，不用词行数
   代替句数。

### 一致率与分母

- **原始一致率**：共同项中三态相同数 / 两侧 key 并集 `共同 + 仅左 + 仅右`；
  `unknown→unknown` 记为原始状态相同。
- **严格一致率**：共同项中严格状态相同数 / 同一并集；`error→error`、`limit→limit`、
  `no_llm→no_llm`、`skip→skip`、`unknown→unknown` 只表示状态相同，不代表已得到有效判定。
- **有效判定一致率**：只在两侧都是严格 true/false 的共同项内计算
  `相同数 / 有效共同项`；error/limit/no_llm/skip/unknown 不进入分母。另报两侧有效判定
  覆盖率，避免只看一个高一致率。
- **句级状态一致率**：共同句键中整句状态相同数 / 句键并集。
- **准入重合率**：两侧都准入的句数 / 至少一侧准入的句数；另列仅左/仅右准入。
- 对角线表示“不与自己比较”，写 `—`；分母为 0 时写 `N/A (0/0)`，
  严格列不可用时写 `N/A（缺列，请重新导出）`，句级不可用时写 `N/A（需 JSONL）`。

### CSV 严格列兼容

新版 CSV 用 `extractable`、`grammar_semantic`、`逐词判定来源` 三列复算严格状态。
旧版四列组 `extractable`、`grammatical`、`spatial_coherent`、`逐词判定来源`，
以及旧 v3 四列组 `extractable`、`grammar`、`semantic`、`逐词判定来源` 仍可读：
读取时都按共享契约 `grammar_semantic_value` 合并（任一明确 False 即 False，两者都
True 才 True），不在比较脚本里另写一套合并逻辑。三组严格列全无时无法反推严格
状态，仍输出原始 extractable 一致率，严格指标记 `N/A（缺列，请重新导出）`，不把
缺列伪装成生产 `error`。**表头出现重复列名**（例如手工合表留下两个
`grammar_semantic`）会在读取行之前直接报错：`DictReader` 会静默取最后一列，可能
反转严格结论。列组混用（同时给新列和旧列，或同时给两组旧列），或只出现一组的
一部分列，同属导出损坏/拼接，直接报错。新版导出脚本写全新三列及展示用的
`严格状态`、`整句准入`。

`逐词判定来源` 与生产 `verdict_status` 一样按**原样字符串**判断
`error` / `limit` / `no_llm`，读取时不做 `strip()`：`" limit "` 不是 `limit`，
CSV 与 JSONL 必须得到同一严格状态。`candidate_stats` 的 CSV 读取同样保真该列，
其余字段仍去首尾空白。

角色迁移追加列（`figure/ground/event/requirements/...`）同样按“缺列即降级”处理：
旧 CSV 没有这些列时，`必填角色满足` 记为未知；三项角色齐全仍可由旧
`目标物/参照物/动词` 计算。新 CSV 中这些追加列可复算 completeness，但角色列和
required 列不一致、或 `required_complete` 非空而 `requirements` 缺失/为空时会报错，
不会静默择一。

示例（数值仅示意格式，实际以当次并集分母为准）：

```text
| 文件 | 01_20261029 | 02_20261031 | 03_20261103 |
| --- | ---: | ---: | ---: |
| 01_20261029 | — | 92.82% (7649/8241) | 89.67% (7182/8009) |
| 02_20261031 | 92.82% (7649/8241) | — | 91.03% (88544/97269) |
| 03_20261103 | 89.67% (7182/8009) | 91.03% (88544/97269) | — |
```

### 对齐口径

```text
base = (源文件, 原句, 方位词, 方位词字符偏移)
key  = base + (同一 base 在该文件中按原始顺序出现的序号,)
```

- 字符偏移是方位词在最终 `sentence` token 列表中的起始位置，可由 `sum(len(token) for token in tokens[:index])` 得到；重新分词不会改变它；
- 新语料的 `sentence` 已去掉空白 SPACE，偏移按这个最终词列表计算；不以 `raw_sentence` 或角色 `char_spans` 代替；
- `JSONL行号` 不参与对齐：不同批次记录增删会让行号整体平移；
- v3 的 `candidate.index` 只作展示列，不进入 base/key；同一 base 的重复出现由末尾序号区分；
- 三元组 `(目标物, 参照物, 动词)` 不参与 key，角色为空或 grounding 变化不会拆散同一条判定；
- 旧 `target/reference/verb` 与新 `figure/ground/event` 只影响角色展示和 required 统计，不进入对齐 key；
- 实际存在的 verdict 中 `extractable=None`（典型 limit/error；旧数据可能含逐词 no_llm）作为 `unknown` 参与统计，不跳过、不当成 `false`；真实 `no_llm` 记录 `verdicts=[]`，不产生比较行；
- 同一 base 重复出现时按原始顺序配对；一侧多出/缺少时存在配对歧义，`summary.md` 会给出警告和相同判断数范围。

### 用法

```bash
# 自动发现全部筛选 CSV，输出到默认时间戳目录
python analyze_tools/extract/compare_extract_verdicts.py

# 只比较最新两份
python analyze_tools/extract/compare_extract_verdicts.py --latest 2

# 显式比较三个 CSV
python analyze_tools/extract/compare_extract_verdicts.py \
  results/extract_result/location_corpus_with_locative_split_20261029.screening_verdicts.csv \
  results/extract_result/location_corpus_with_locative_split_20261031.screening_verdicts.csv \
  results/extract_result/location_corpus_with_locative_split_20261103.screening_verdicts.csv

# 比较 JSONL
python analyze_tools/extract/compare_extract_verdicts.py \
  results/extract_result/location_corpus_with_locative_split_20261031.jsonl \
  results/extract_result/location_corpus_with_locative_split_20261103.jsonl

# 指定输出目录（必须尚不存在）
python analyze_tools/extract/compare_extract_verdicts.py \
  --output-dir analyze_results/extract_comparison
```

### 参数

| 参数 | 说明 |
| --- | --- |
| `INPUT ...` | 两个或更多 `.csv` / `.jsonl`；省略时自动发现全部筛选 CSV |
| `-o, --output-dir DIR` | 输出目录；必须尚不存在。省略时写入默认时间戳目录 |
| `--latest N` | 仅无位置参数模式可用，只比较最新 N 份 CSV |
| `--max-files N` | 最多加载多少个文件，默认 20；`0` 表示不限制 |
| `--progress-every N` | 每读取多少行/记录打印一次进度，默认 50000；`0` 关闭 |

### 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 全部文件对的两侧并集都大于 0 |
| `1` | 至少一对两侧都没有判定行（并集为 0）；其余 pair 和输出文件仍然有效，矩阵对应单元格为 `N/A (0/0)` |
| `2` | 输入不足、重复输入、格式混合、文件损坏/缺列、输出目录冲突或写入失败 |

### 资源与限制

- 每个输入文件只加载一次；常驻内存约为所有输入判定投影之和（JSONL 另含句级索引）。
  读取器产出的行已经编号，pair 比较走 `keyed=True` 不再复制整份投影；每对结束显式
  `del comparison`，避免下一对构造期间旧对象仍驻留。N 个文件仍会生成
  `N(N-1)/2` 个 pair CSV，输出与时间为 `O(N²)`，但不额外复制 N 份行对象。
- 全量明细 CSV 可能很大（三份真实结果约 166MB），但不做静默截断。
- 原始指标只比较 `extractable` 的 true/false/unknown；严格指标另外读取
  `grammar_semantic`（旧 CSV 为 `grammatical` + `spatial_coherent` 或
  `grammar` + `semantic` 合并）与逐词来源，理由文本不参与一致率。
- 句级指标只对 JSONL 计算；CSV 缺 `verdicts=[]` 的记录，不能反推句级全量。
- 新版严格三列与两组旧四列组全缺时降级为“原始指标可用、严格指标 N/A”；只缺
  一组的一部分、列组混用、或表头有重复列名会报错。
- 重复 base 的顺序配对歧义无法完全消除；`summary.md` 的警告只量化原始 extractable
  的相同数范围，严格状态和句级指标存在同样的配对歧义但未量化，解释时不能假定它们无歧义。

---

## export_extract_verdicts_csv.py

把筛选结果 JSONL 中的逐词判定（true/false/unknown）导出为 CSV。

- 模型判定在 `screening.verdicts[]` 中；`True`/`False` 导出为 `true`/`false`；
- 实际存在的 verdict 中，`extractable=None`（典型为 limit/error）导出为 `unknown`，不再跳过；
- 真实 `no_llm` 记录是记录级状态，`screening.verdicts=[]`，只计入读取记录数，不产生 CSV 行，也不会从 grounding 候选补造 `unknown`；
- 空文件或没有任何 verdict 的输入会成功写出仅含表头的 CSV（退出码 0）；
- 目标物、参照物、动词来自 `localization_grounding.candidates[]`，按 `verdict.index == candidate.index` 对应；新语料取 `figure/ground/event`，旧语料回退 `target/reference/verb`；
- 新语料的 `event` 允许为合法 null；`动词` 列为空不自动代表 grounding 失败；
- 导出 `角色齐全`（三项都非空）与 `必填角色满足`（只检查 candidate.requirements 中为 true 的角色）两个不同口径；缺 requirements 时 `必填角色满足` 为空，不当作不合格；
- 同时导出 `方位词字符偏移`，供比较脚本稳定对齐；
- 一行对应一个方位词判定，同一句可能有多行；
- `--limit X` 只导出输入中的前 X 条语料（按 JSONL 记录计，不按 CSV 行计；空行不计数），
  达到上限后不再读取后续行；`--limit 0` 只写表头。
- 同时写出 `<csv>.summary.json` 与 `<csv>.summary.csv`（UTF-8 BOM），并在 stdout 打印
  总体摘要。stdout/summary 的 final 三态、阶段与字段均带占比（分母分别为句数或候选数，
  0 分母写 `N/A`）。`--overwrite` 同时控制逐候选 CSV 与两个 summary；未加时任一目标
  已存在即拒绝。

### 输出列

```text
JSONL行号, 原句, 源文件, 方位词, 方位词下标, 方位词字符偏移,
目标物, 参照物, 动词,
模型判定, 判定理由, 判定来源, 整句筛选状态,
extractable, grammar_semantic, 逐词判定来源, 严格状态, 整句准入,
figure, ground, event, requirements, requirements_source,
roles_complete, required_complete, extract_schema_version,
candidate_index, token_index, role_status, lexeme_status, screening_status,
candidate_error_stage, candidate_error_reason, migration_incomplete
```

字段口径：

- `模型判定` 仍是原始 `extractable` 三态 true/false/unknown；
- `判定理由` 和比较明细的 `左理由`、`右理由` 读取候选 `screening` 或逐词 verdict 的
  `extractable_reason`；仅缺少该键时回读旧 `reason`，新值为空时保留空值；
- `目标物/参照物/动词` 是旧展示列，分别来自 `figure/ground/event`；
- `figure/ground/event` 是规范角色列，旧语料没有新字段时从旧角色回退；
- `requirements` 保存该候选的必填角色布尔对象；`requirements_source` 为 `explicit`、`legacy` 或空串；
- `roles_complete` 表示三项角色文本是否都非空；
- `required_complete` 只检查 requirements 中为 true 的角色；空串表示无法确定（旧 CSV 或无 candidate），不是 false；
- `extract_schema_version` 原样记录新语料的 `2.0` / `3.0`，旧语料留空；
- `extractable`/`grammar_semantic` 写小写 true/false，缺失写空串，不把 null 伪装成
  false；`grammar_semantic` 是原 `grammatical`（语法）+ `semantic`/`spatial_coherent`
  （语义）的契约合并值，旧记录行也写这一列；
- `判定来源` 为兼容列，缺失时回退到整句 `screening.source`；
- `逐词判定来源` 只写该 verdict 自己的 `source`，供比较脚本按生产
  `verdict_status` 复算；
- `严格状态` 是展示用严格状态：旧语料为 true/false/error/limit/no_llm，v3 另有
  skip/unknown；比较脚本从原始字段复算，不直接信任该列；
- `整句准入` 按“整句 true 或 no_llm”写 true/false；
- `candidate_index`/`token_index`/`role_status`/`lexeme_status`/`screening_status`
  是 v3 候选级列；旧记录写空串；v3 与旧记录都只写一个 `grammar_semantic`，不再写
  `grammar`/`semantic` 两列；
- `candidate_error_stage`/`candidate_error_reason`/`migration_incomplete` 保留候选
  错误与迁移证据，使 CSV 能复算 final 三态与 eligible；旧记录写空串。

输出为 UTF-8 BOM CSV，默认写到输入文件旁：

```text
<输入名>.screening_verdicts.csv
<输入名>.screening_verdicts.csv.summary.json
<输入名>.screening_verdicts.csv.summary.csv
```

### 用法

```bash
# 不传输入：自动选 results/extract_result 下最新的 JSONL
python analyze_tools/extract/export_extract_verdicts_csv.py

# 指定输入
python analyze_tools/extract/export_extract_verdicts_csv.py \
  results/new_extract_result_ds/location_corpus_with_locative_split_20261109.jsonl

# 指定输出路径；目标已存在时必须显式加 --overwrite
python analyze_tools/extract/export_extract_verdicts_csv.py \
  results/extract_result/location_corpus_with_locative_split_20261031.jsonl \
  --out analyze_results/extract_verdicts.csv --overwrite

# 只导出前 100 条语料（按 JSONL 记录计；一条语料可能写出多行）
python analyze_tools/extract/export_extract_verdicts_csv.py \
  results/extract_result/location_corpus_with_locative_split_20261031.jsonl \
  --limit 100
```

### 参数

| 参数 | 说明 |
| --- | --- |
| `input` | 可选，筛选结果 JSONL；省略时自动选最新一份 |
| `-o, --out PATH` | 输出 CSV 路径；默认与输入同目录同名加 `.screening_verdicts.csv` |
| `--overwrite` | 允许覆盖已存在的逐候选 CSV 与两个 summary 文件 |
| `--limit X` | 只导出前 X 条语料（按 JSONL 记录计，空行不计数）；`0` 只写表头；默认全部 |
| `--progress-every N` | 每读取多少行打印一次进度，默认 50000；`0` 关闭 |

### 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 导出成功 |
| 非零 | 输入不存在、输出已存在但未加 `--overwrite`、JSON 非法、输出与输入同文件等 |

---

## 测试

专项回归统一放在 `tests/`（沿用仓库现有忽略规则，默认不入库）：

```bash
python -m unittest discover -s tests -p "test_extract_analysis.py" -v
python -m unittest discover -s tests -p "test_extract_analysis_v2.py" -v
python -m pytest tests/test_candidate_stats.py -q
python -m pytest tests/test_extract_analysis_v3.py -q
python -m unittest discover -s tests -p "test_cli_help.py" -v
```

测试使用临时语料，覆盖迁移后的仓库根路径、导出/比较兼容、句对拒绝和输出保护。
