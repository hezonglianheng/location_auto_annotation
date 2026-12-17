[返回项目说明](../../../README.md) · [文档导航](../../../README.md#文档导航)

[← 分析工具总览](../README.md) · [extract 核心模块](../../extract/README.md) · [replace 工具](../replace/README.md)

# extract 原句结果分析

这一组脚本专门分析 **extract 原句筛选结果**（`python extract` / `pipeline.py` 产出的原句 JSONL），帮你把逐方位词判定摊开成表格，或者把多批结果放在一起比一比。命令都从仓库根目录执行。

> **不要拿它分析 replace 句对！** 检测到 `pair_schema_version` 或 `pair_screening` 的 JSONL 会直接报错。句对请去 [replace 工具说明](../replace/README.md)。另外，旧版工具曾从句对里导出的逐词 CSV 已经丢失替换侧信息，不能拿来补救成句对 CSV，必须从原 replace JSONL 重新导出。

脚本同时兼容旧版 `target/reference/verb` 三元组和新版 `figure/ground/event` 角色；旧中文展示列 `目标物/参照物/动词` 仍保留，并分别映射到 `figure/ground/event`，新版 JSONL 不需要双写旧角色。

| 文件 | 定位 |
| --- | --- |
| [`export_extract_verdicts_csv.py`](../../../analyze_tools/extract/export_extract_verdicts_csv.py) | 从 extract JSONL 导出逐词判定 CSV（及可复算的严格状态、两份 summary） |
| [`compare_extract_verdicts.py`](../../../analyze_tools/extract/compare_extract_verdicts.py) | 对比两份或多份结果，输出一致率、矩阵、差量和明细 |
| [`candidate_stats.py`](../../../analyze_tools/extract/candidate_stats.py) | 导出/比较共用的候选级统计模块（也支持 CSV 统计） |
| [`verdict_status.py`](../../../analyze_tools/extract/verdict_status.py) | 纯标准库的逐词/整句状态镜像，和生产的严格状态口径一致 |
| [`grounding_fields.py`](../../../analyze_tools/extract/grounding_fields.py) | 新旧角色与 `requirements` 的只读归一化 |

> 自动发现仍保留旧默认路径 `results/extract_result` 和旧文件名规则，可能选到历史数据。**建议始终显式写上当前输入路径。**

---

## 1. 导出逐词判定：`export_extract_verdicts_csv.py`

把筛选结果 JSONL 中的逐方位词判定（`true` / `false` / `unknown`）导出成一行一个判定的 CSV，方便 Excel 直接打开和人工审查。

```bash
# 不传输入：自动选 results/extract_result 下最新的匹配 JSONL
python analyze_tools/extract/export_extract_verdicts_csv.py

# 明确指定输入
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

### 输入与输出

输入是 extract 原句筛选 JSONL。模型判定在 `screening.verdicts[]` 中：

- `True` / `False` 导出为 `true` / `false`；
- 实际存在的 verdict 若 `extractable=None`（典型为 `limit` / `error`），导出为 `unknown`，不会跳过；
- 真实 `no_llm` 记录是记录级状态，`screening.verdicts=[]`，只计入读取记录数，不产生 CSV 行，也不会从 grounding 候选补造 `unknown`；
- 空文件或没有任何 verdict 的输入会成功写出仅含表头的 CSV（退出码 0）。

默认输出到输入文件旁，生成三件套（CSV 为 UTF-8 BOM）：

```text
<输入名>.screening_verdicts.csv
<输入名>.screening_verdicts.csv.summary.json
<输入名>.screening_verdicts.csv.summary.csv
```

stdout 会打印总体摘要；`summary.csv` 是 long-format 统计表。`--overwrite` 同时控制逐候选 CSV 与两个 summary；未加时任一目标已存在都会拒绝。

### CSV 列与字段口径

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

几个容易混淆的点：

| 列 | 含义 |
| --- | --- |
| `方位词字符偏移` | 方位词在最终 `sentence` token 列表中的起始位置（`sum(len(tok) for tok in tokens[:index])`），供比较脚本稳定对齐 |
| `目标物/参照物/动词` | 旧展示列，分别来自 `figure/ground/event`；新版 `event` 允许合法为 `null`，所以“动词”为空不自动等于 grounding 失败 |
| `figure/ground/event` | 规范角色列；旧语料没有新字段时从旧角色回退 |
| `requirements` / `requirements_source` | 该候选的必填角色布尔对象；来源为 `explicit`、`legacy` 或空串 |
| `roles_complete` | 三项角色文本是否都非空（“齐全”口径） |
| `required_complete` | 只检查 `requirements` 中为 true 的角色；空串表示无法确定（旧 CSV 或无 candidate），不是 false |
| `模型判定` | 原始 `extractable` 三态 `true/false/unknown` |
| `判定理由` | 读取候选 `screening` 或逐词 verdict 的 `extractable_reason`；仅缺该键时回读旧 `reason`，新值为空时保留空值 |
| `extractable` / `grammar_semantic` | 写小写 `true`/`false`，缺失写空串，不把 `null` 伪装成 `false`；`grammar_semantic` 是原 `grammatical`（语法）+ `semantic`/`spatial_coherent`（语义）的契约合并值 |
| `判定来源` / `逐词判定来源` | `判定来源` 是兼容列，缺失时回退整句 `screening.source`；`逐词判定来源` 只写该 verdict 自己的 `source`，供比较脚本复算严格状态 |
| `严格状态` | 展示用严格状态：旧语料 `true/false/error/limit/no_llm`，v3 另有 `skip/unknown`；比较脚本会从原始字段复算，不直接信任此列 |
| `整句准入` | 按“整句 `true` 或 `no_llm`”写 `true/false` |
| v3 候选列 | `candidate_index`/`token_index`/`role_status`/`lexeme_status`/`screening_status`；旧记录写空串 |
| 错误与迁移列 | `candidate_error_stage`/`candidate_error_reason`/`migration_incomplete` 保留错误与迁移证据，使 CSV 能复算最终三态与 eligible；旧记录写空串 |

一行对应一个方位词判定，同一句可能有多行。`extract_schema_version` 原样记录新语料的 `2.0` / `3.0`，旧语料留空；v3 与旧记录都只写一个 `grammar_semantic`，不再拆 `grammar` / `semantic` 两列。

### 参数

| 参数 | 说明 |
| --- | --- |
| `input` | 可选，extract 筛选结果 JSONL；省略时自动选 `results/extract_result/location_corpus_with_locative_split_*.jsonl` 中最新的一份 |
| `-o, --out PATH` | 输出 CSV 路径；默认与输入同目录同名加 `.screening_verdicts.csv` |
| `--overwrite` | 允许覆盖已存在的逐候选 CSV 与两个 summary 文件 |
| `--limit X` | 只导出前 X 条语料（按 JSONL 非空记录计，不按 CSV 行计）；`0` 只写表头；默认全部 |
| `--progress-every N` | 每读取多少行打印一次进度，默认 50000；`0` 关闭 |

### 退出码与排错

- `0`：导出成功（空输入写出仅表头也算成功）。
- 非零：输入不存在、输出已存在却没加 `--overwrite`、JSON 非法、输出与输入是同一文件、检测到 replace 句对或 v3 记录校验失败等。错误信息通常带来源文件和行号，先顺着行号看那一条记录。

记住 `--limit` 的“省事代价”：达到上限后不再读取或校验后续行，后面的损坏或重复不会被发现；需要全量校验就别加它。

---

## 2. 多结果比较：`compare_extract_verdicts.py`

把两份或多份 extract 结果放在同一把尺子下比较。脚本每个输入文件只加载一次，对所有文件对做两两比较：

- 每一对生成一份逐项明细 CSV；
- 另生成总体报告 `summary.md`，包含单文件统计、两两汇总和一致性矩阵。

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
  results/extract_result/location_corpus_with_locative_split_20261031.jsonl \
  results/extract_result/location_corpus_with_locative_split_20261103.jsonl \
  --output-dir analyze_results/extract_comparison
```

### 输入要求

支持两种同构结果文件，**同一次运行必须全部是同一种格式**：

- `*.screening_verdicts.csv`：每行一个逐词判定，必须包含 `方位词字符偏移` 列；候选级统计读取 `role_status` / `lexeme_status` / `screening_status` / `candidate_index` / `candidate_error_*` / `migration_incomplete`，阶段列缺失记 `N/A`，不伪造成 pass/skip；候选分组优先用 `JSONL行号`，缺行号时用 `(源文件, 原句)`。
- `*.jsonl`：直接从 JSONL 的 `screening.verdicts[]` 和 grounding 候选投影，同时可计算句级指标。

至少需要两个输入；重复文件（包括符号链接指向同一文件）会被拒绝。不传位置参数时，自动发现 `results/extract_result` 下全部 `location_corpus_with_locative_split_*.screening_verdicts.csv`，按文件名中的日期再按文件名排序。

### 对齐口径

```text
base = (源文件, 原句, 方位词, 方位词字符偏移)
key  = base + (同一 base 在该文件中按原始顺序出现的序号,)
```

- 字符偏移按最终 `sentence` token 列表计算；新语料的 `sentence` 已去空白，不用 `raw_sentence` 或角色 `char_spans` 代替；
- `JSONL行号` 不参与对齐，批次增删不会因行号平移而错配；
- v3 的 `candidate.index` 只做展示，不进 key；同一 base 重复出现由末尾序号区分；
- 三元组 `(目标物, 参照物, 动词)` 不参与 key，角色为空或 grounding 变化不会拆散同一条判定；旧角色与新角色只影响展示和 required 统计；
- 实际存在但 `extractable=None` 的 verdict 作为 `unknown` 参与统计，不跳过也不当 `false`；真实 `no_llm` 记录 `verdicts=[]`，不产生比较行；
- 同一 base 重复出现时按原始顺序配对；一侧多出/缺少会产生配对歧义，`summary.md` 会给出警告和相同判断数范围。

### 三层口径，别把它们混为一谈

1. **原始 extractable 三态**：只比 `extractable` 的 `true` / `false` / `unknown`。保留这一层主要为了对照旧报告；`extractable=true` 不自动代表下游可用（还要看 `grammar_semantic`）。
2. **严格逐词状态**：按生产 `verdict_status` 口径，旧数据为 `true / false / error / limit / no_llm`，v3 候选另有 `skip / unknown`，共七种。`error` 是调用/输出异常或字段不完整，`limit` 是额度未送，`no_llm` 是未启用 LLM；它们各自独立、绝不互算相同。只有 `true` 和 `false` 是有效判定；严格 true 要求 `extractable` 与合并后的 `grammar_semantic` 全为 true，且来源不是 `error/limit/no_llm`。旧记录的 `grammatical` + `semantic`/`spatial_coherent` 按“任一明确 False 即 False，两者都 True 才 True，其余 unknown”合并。
3. **整句状态与下游准入（仅 JSONL）**：按 `screening_status` 统计整句严格状态（v3 含 `skip/unknown`），并按“`true` 或 `no_llm`”比较下游准入句集。CSV 会漏掉 `verdicts=[]` 的 `no_llm` 句，因此 CSV 的句级指标记 `N/A（需 JSONL）`，不会拿词行数假装句数。

一致率和分母：

- **原始一致率** = 共同项三态相同数 / 两侧 key 并集（共同 + 仅左 + 仅右）；`unknown→unknown` 算原始状态相同。
- **严格一致率** = 共同项严格状态相同数 / 同一并集；`error→error`、`limit→limit`、`no_llm→no_llm`、`skip→skip`、`unknown→unknown` 只表示状态相同，不代表拿到了有效判定。
- **有效判定一致率** = 只取两侧都是严格 `true/false` 的共同项，相同数 / 有效共同项；`error/limit/no_llm/skip/unknown` 不进分母。同时报两侧有效判定覆盖率，避免只看一个高一致率。
- **句级状态一致率** = 共同句键中整句状态相同数 / 句键并集。
- **准入重合率** = 两侧都准入的句数 / 至少一侧准入的句数，同时列仅左/仅右准入。
- 对角线写 `—`（不与自己比）；0 分母写 `N/A (0/0)`，缺严格列写 `N/A（缺列，请重新导出）`，CSV 句级写 `N/A（需 JSONL）`。

### 输出文件

默认输出到 `analyze_results/compare_verdicts/<YYYYmmdd_HHMMSS>/`，也可用 `--output-dir` 指定一个**尚不存在**的目录（已存在会报错）。三份输入时的目录示例：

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

- `file_stats.csv`：每个文件的候选级 long-format 统计（`scope/word/metric/count/denominator/pct`）。
- `delta_stats.csv`：以第一个文件为基准，逐 **overall** 指标给出数量差、占比和百分点差。
- `word_delta_stats.csv`：同样字段但 `scope=word`，逐词输出全部 `by_word` 指标相对基准的差量；缺失词的一侧数量记 0、占比记 `N/A`。
- `01_`、`02_` 是本次运行的输入序号，标签由输入文件名生成，仅本次有效，不承诺跨运行稳定。
- 三者均为 UTF-8 BOM。

#### 两两明细 CSV

列固定为：

```text
比较结果, 左侧行号, 右侧行号, 源文件, 原句, 方位词, 方位词字符偏移, 重复序号,
左方位词下标, 右方位词下标,
左目标物, 左参照物, 左动词, 右目标物, 右参照物, 右动词,
左判定, 右判定, 左严格状态, 右严格状态, 严格比较结果,
左extractable, 左grammar_semantic, 右extractable, 右grammar_semantic,
左逐词来源, 右逐词来源, 左整句状态, 右整句状态,
三元组是否变化, 左理由, 右理由,
左角色齐全, 左必填角色满足, 右角色齐全, 右必填角色满足,
左schema版本, 右schema版本
```

`比较结果` 只反映原始 `extractable` 三态；`严格比较结果` 反映严格状态。`左/右extractable`、`左/右grammar_semantic` 写小写 `true/false` 或空串；`grammar_semantic` 是语法+语义的契约合并值。`左/右角色齐全` 看三项角色文本是否都非空；`左/右必填角色满足` 只检查该候选 `requirements` 中为 true 的角色，空串表示旧 CSV 或没有 candidate、无法确定。

行顺序为：共同相同/不同项（按左侧原始顺序）→ 仅左侧 → 仅右侧。CSV 使用 UTF-8 BOM。

#### `summary.md` 里有什么

包含输入清单与逐词状态分布、单文件 v3 候选级统计、多文件总体差异、逐词差异、句级状态与下游准入（仅 JSONL）、两两词级/句级对比、逐词严格状态转移、五组一致性矩阵（原始 extractable、严格逐词状态、有效判定、句级状态、下游准入句集）以及重复 base 歧义警告和口径说明。

### 参数

| 参数 | 说明 |
| --- | --- |
| `INPUT ...` | 两个或更多 `.csv` / `.jsonl`；省略时自动发现全部筛选 CSV |
| `-o, --output-dir DIR` | 输出目录；必须尚不存在。省略时写默认时间戳目录 |
| `--latest N` | 仅无位置参数模式可用，只比较最新 N 份 CSV |
| `--max-files N` | 最多加载多少个文件，默认 20；`0` 表示不限制 |
| `--progress-every N` | 每读取多少行/记录打印一次进度，默认 50000；`0` 关闭 |

### 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 全部文件对的两侧并集都大于 0 |
| `1` | 至少一对两侧都没有判定行（并集为 0）；其余 pair 和输出文件仍有效，矩阵单元格为 `N/A (0/0)` |
| `2` | 输入不足、重复输入、格式混合、文件损坏/缺列、输出目录冲突或写入失败 |

### 限制与排错

- **CSV 严格列兼容**：新版用 `extractable`、`grammar_semantic`、`逐词判定来源` 复算严格状态；旧四列组 `extractable/grammatical/spatial_coherent/逐词判定来源` 和旧 v3 四列组 `extractable/grammar/semantic/逐词判定来源` 仍可读，统一按共享契约合并。三组全缺时只输出原始一致率，严格指标记 `N/A（缺列，请重新导出）`，不会把缺列伪装成生产 `error`。
- **损坏的表头要报错，不要“将就”**：表头出现重复列名（例如手工合表留下两个 `grammar_semantic`）、列组混用（新旧一起给）、或某组只写了一半，都直接报错。`逐词判定来源` 按原样字符串判断 `error/limit/no_llm`，不做 `strip()`——`" limit "` 不是 `limit`。
- **角色追加列的降级**：旧 CSV 没有 `figure/ground/event/requirements/...` 时“必填角色满足”记未知，三项齐全仍可由旧列计算；新 CSV 里角色列与 required 列不一致，或 `required_complete` 非空但 `requirements` 缺失/为空时会报错，不静默择一。
- **v3 候选校验更严**：声明 `schema_version="3.0"` 却没带 `sentence/tokens/sources/candidates[]` 等结构不会降级成 legacy，会按生产校验拒绝；CSV v3 行也会校验六态、阶段枚举和字段一致性，错误带文件和行号。
- **资源占用**：每个输入文件只加载一次；全量明细 CSV 可能很大（三份真实结果约 166MB），但不会静默截断。N 个文件会生成 `N(N-1)/2` 个 pair CSV，输出与时间为 `O(N²)`。
- **重复 base 的歧义**：顺序配对无法完全消除歧义；`summary.md` 的警告只量化原始 extractable 的相同数范围，严格和句级指标也有同样歧义，解释结果时别假定它们绝对无歧义。

---

## 3. 候选级统计口径：`candidate_stats.py`

`candidate_stats.py` 是导出与比较共用的纯标准库模块，没有独立命令行入口。它的统计**不经过** consumer 过滤：主文件每条有效记录、每个 `candidates[]` 都进入候选分母，包括 `fail` / `skip` / `error` / `no_llm` / `limit` 和迁移不完整的候选。

| 字段 | 定义 | 分母 |
| --- | --- | --- |
| `overall.sentences` | 有效记录数；JSONL 指每个非空合法 JSON 对象行，CSV 按 `JSONL行号` 分组，缺行号时按 `(源文件, 原句)` | — |
| `overall.candidates` | 所有记录候选数之和；v3 读取全部 `candidates[]`，旧格式沿用 selected-only 语义并标记 `legacy=true` | — |
| `candidate_final` | 候选最终三态 `pass` / `fail` / `skip` | 候选数 |
| `sentence_final` | 整句最终三态 `pass` / `fail` / `skip` | 句数 |
| `stages` | `role_extract` / `lexeme_check` / `screening` 各自 `pass` / `fail` / `skip` / `na`；`screening` 另含原始六态 | 候选数 |
| `screening_fields` | `grammar_semantic` / `extractable` 的 `true` / `false` / `unknown` | 候选数 |
| `eligible` | 生产准入候选数，以及至少一个 eligible 候选的句数 | 候选数 / 句数 |
| `by_word.<词>` | 同构候选指标，另加 `sentences`（含该词的句数） | 对应用词候选数或含该词句数 |

同一句同词多次出现只算一句；一句可同时计入多个词。所有逐词候选数之和等于全局候选数；百分比固定两位小数，0 分母写 `N/A`，构造差值时用未舍入的 `count / denominator`。

最终三态（仅用于统计，不改变生产准入）：

- **candidate final pass**：`role_extract.status=pass` 且 `lexeme_check.status=pass` 且 `screening.status=pass`，且无 `candidate.error`、无 `migration.incomplete`。
- **candidate final fail**：任一阶段 `status=fail`（fail 优先于 pass）。
- **candidate final skip**：其余情况，如 `no_llm` / `limit` / `error` / `skip`、前序 skip、迁移不完整、工程错误。
- **sentence final pass**：至少一个 candidate final pass；**sentence final fail**：没有 pass 且至少一个 candidate final fail；**其余 skip**。

旧格式没有候选阶段证据时，`stages.*.na` 记 N/A，不伪造成 pass 或 skip；`screening_fields.grammar_semantic` 按共享契约合并旧键，`extractable` 的 `null`/缺失记 `unknown`；旧 candidate final 用旧逐词严格状态近似（`true→pass`、`false→fail`、其余→skip），顶层标 `legacy=true`。旧 JSONL 按整句生产准入近似 eligible，旧 CSV 优先读 `整句准入` 列；旧 CSV 无法表示没有逐词 verdict 的记录，句级/候选数与 JSONL 不保证完全一致。

旧 JSONL 的候选块按实际数据选择：优先 `direction_grounding`，其次 `localization_grounding`，都没有时看 `screening.kind` / 顶层 `kind`，因此旧 direction 记录不会被误读成 localization 而丢光候选。

统计结果是可直接 `json.dumps` 的对象（`schema="extract_candidate_stats"`、`schema_version="2.0"`），`flatten_stats` 展开为固定列 `scope, word, metric, count, denominator, pct` 的 long-format 行；导出的 `<csv>.summary.csv` 和比较目录的 `file_stats.csv` 都使用这一结构。`STATS_SCHEMA_VERSION` 因 `screening_fields` 从三项变两项已升到 `2.0`，自定义解析 summary 的调用方需要同步字段名。

---

## 4. 测试

```bash
python -m unittest discover -s tests -p "test_extract_analysis.py" -v
python -m unittest discover -s tests -p "test_extract_analysis_v2.py" -v
python -m pytest tests/test_candidate_stats.py -q
python -m pytest tests/test_extract_analysis_v3.py -q
python -m unittest discover -s tests -p "test_cli_help.py" -v
```

测试使用临时语料，覆盖迁移后的仓库根路径、导出/比较兼容、句对拒绝和输出保护。
