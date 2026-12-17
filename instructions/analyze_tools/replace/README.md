[返回项目说明](../../../README.md) · [文档导航](../../../README.md#文档导航)

[← 分析工具总览](../README.md) · [replace 核心模块](../../replace/README.md) · [extract 工具](../extract/README.md) · [annotate 工具](../annotate/README.md)

# replace 句对结果分析

这里有两个只读工具，专门伺候 `python replace` 输出的 `pair_schema_version="1.0"` 句对结果。它们支持方位词和趋向动词，A（原句侧）/ B（改写句侧）并排展示，**不会读取从原句继承的顶层 `screening`、`localization_grounding` 或 `direction_grounding`**。

两个入口都只读输入、只用 Python 标准库，可以直接执行脚本，也可以用 `python -m analyze_tools.replace.<模块名>`。**输入必须显式指定**——这里不根据旧目录或修改时间自动挑结果。

| 入口 | 用途 |
| --- | --- |
| [`export_replace_pairs_csv.py`](../../../analyze_tools/replace/export_replace_pairs_csv.py) | 把 replace JSONL 拍平成一行一个句对的 A/B 并列 CSV |
| [`compare_replace_pairs.py`](../../../analyze_tools/replace/compare_replace_pairs.py) | 按唯一 `candidate_key` 比较两份或多份结果（JSONL / 导出 CSV 可混用） |

---

## 1. 导出句对 CSV：`export_replace_pairs_csv.py`

```bash
# 默认输出 results/new_replace_result_ds/replace-20261110.replace_pairs.csv
python analyze_tools/replace/export_replace_pairs_csv.py results/new_replace_result_ds/replace-20261110.jsonl

# 指定输出文件
python analyze_tools/replace/export_replace_pairs_csv.py results/location_pairs.jsonl \
  --out analyze_results/pairs.csv

# 只导出前 100 条非空句对记录（一条记录一个 candidate_key，对应一行 CSV）
python analyze_tools/replace/export_replace_pairs_csv.py results/location_pairs.jsonl --limit 100
```

### 导出的样子

一行一个句对，保持输入顺序；同一句的不同替换词/位置各自成行，绝不展开成继承的全部逐词 verdict。**所有状态都保留**，包括改写失败或未判定的句对，不只导出通过项。

默认输出为输入文件旁的 `<输入名>.replace_pairs.csv`，UTF-8 BOM 编码，Excel 打开不乱码。

公共列：

```text
JSONL行号, 句对版本, candidate_key, 源文件, 语料类型, 替换词, 句对状态
```

A 为原句侧，B 为改写句侧；以下每列都有 `A`、`B` 前缀并列存储：

```text
句子, 切片, 关注词, 关注词下标, 目标物, 参照物, 动词,
判定, 句法语义合理, 理由, 判定来源
```

例如 `A句子`、`B句子`、`A判定`、`B判定`、`A句法语义合理`、`B理由`。`切片` 写成 JSON 数组，token 下标从 0 开始。理由里的逗号/换行由标准 CSV 引号保留，**别用文本行数去猜 CSV 记录数**。

读取时也接受旧表头：每侧 `语法正确` + `空间自洽` 两列。但新旧表头不能混用（同一侧混用或 A/B 两侧分别用新旧格式都会报错），旧表头只出现一半也会明确报错，不会把缺列静默当成空值。

### 字段从哪来

| CSV 信息 | JSONL 来源 |
| --- | --- |
| 替换词 | `candidate.replacement` |
| 句对状态 | `pair_screening.status` |
| A/B 判定 | `pair_screening.a/b.extractable` |
| A/B 句法语义合理 | `pair_screening.a/b.grammar_semantic`；旧句对读取 `grammatical` + `semantic`（或旧字段 `spatial_coherent`）并按契约合并 |
| A/B 理由、来源 | `pair_screening.a/b.extractable_reason`、`source`；仅在缺 `extractable_reason` 时回读旧 `reason`，新值为空则保留空值 |
| A/B 关注词、下标 | `focus_word` / `focus_word_b` 的 `word`、`index` |
| A/B 句子、切片 | `pair.a/b.sentence`、`slice`；句子缺失时可由同侧切片拼接 |
| A/B 三元组 | 同侧关注词的 `grounding`，缺失/`null` 时回退同侧 `pair.a/b.grounding` |

新旧合并口径：新数据只写 `grammar_semantic`；旧 JSONL/旧 CSV 的 `grammatical` 与 `semantic`/`spatial_coherent` 由 `extract.records.grammar_semantic_value()` 合并——任一明确 `false` → `false`，两项都为 `true` → `true`，其余（缺键、`null`）→ 未判定。这只是历史准入状态的等价投影，不代表用新判据重判过旧语料。

布尔值只接受真正的 `true` / `false` / `null`。CSV 中写小写 `true`、`false`，`null` 写空串，**不会写成 false**。缺失角色也留空、不猜补；趋向动词的 verb 为空不会导致整条句对被丢弃。保存的是原始模型字段和原始句对状态，不根据分析器自行重算通过/失败。

CSV 读取支持超过标准库默认 128 KiB 的长字段（上限 `2^31-1` 字符），结束或报错后恢复进程原字段上限。

### 参数、行为与退出码

| 参数 | 说明 |
| --- | --- |
| `input` | 必填，replace JSONL；不自动发现 |
| `-o, --out PATH` | 可选输出 CSV；默认 `<输入名>.replace_pairs.csv` |
| `--overwrite` | 显式允许覆盖已有输出；输出与输入是同一文件时不允许 |
| `--limit X` | 只导出前 X 条非空句对记录（按 JSONL 记录计，空行不计数）；`0` 只写表头；默认全部 |
| `--progress-every N` | 每 N 条句对显示进度，默认 50000；`0` 关闭 |

- 成功返回 `0`；输入/输出错误返回 `2`。终端会显示 A/B 的 `true`、`false`、未判定数量及句对状态分布。
- 流式写入临时文件，选定范围完整校验成功后才发布；默认拒绝覆盖，所以后续行损坏也不会破坏已有 CSV。
- 达到 `--limit` 后不再读取/校验后续行，限额之外的重复 key、损坏等不会被发现；需要全量校验就不要加 `--limit`。
- 为检查重复 key，会在内存保留 key 与首次行号，但不会把整条原始 JSONL 全量加载。

---

## 2. 比较句对结果：`compare_replace_pairs.py`

```bash
# 直接比较两个 JSONL
python analyze_tools/replace/compare_replace_pairs.py run_a.jsonl run_b.jsonl

# 可混用 JSONL 与上面导出的 CSV
python analyze_tools/replace/compare_replace_pairs.py \
  run_a.jsonl run_b.replace_pairs.csv --output-dir analyze_results/replace_check

# 三份结果 → 三份两两明细 + 一份总体报告
python analyze_tools/replace/compare_replace_pairs.py run_a.jsonl run_b.jsonl run_c.jsonl
```

### 对齐方式

每份文件只读取一次，按唯一 **`candidate_key`** 对齐。JSONL 行号不参与对齐，输入重排不会改变比较结果。多出/缺失的 key 记为仅左/仅右，不会按同一句出现顺序或替换词列表顺序强行配对。

### 比较口径

- **主字段一致率**：共同 key 中 `(A.extractable, B.extractable, pair_screening.status)` 三项全部相同的比例。两侧相同的空值也算字段相同——**这不代表句对合格率，更不表示两次模型都判过了**。
- **A/B 布尔一致率**：分别对 `extractable`、`grammar_semantic` 计算，只纳入左右文件均为布尔值的项；单独列出涉及未判定数量、`true→false` 和 `false→true`。没有可比较布尔项时为 `N/A (0/0)`。
- **句对状态**：逐值比较，单列状态分布和状态转移，不把 `error/limit/no_llm` 简化成 `false`。
- **辅助变化**：A/B 三元组文本、句子、切片、标识上下文（源文件、语料类型、替换词、两侧关注词及下标）变化单独统计，不纳入主字段一致率；相同 key 的文本/上下文变化需要人工检查。
- **理由与来源**：保留在左右明细里，不按措辞算一致性；不套用 extract 的“三角色必须齐全”口径。
- 仅单侧项不进共同项分母；完全无共同项时为 `N/A (0/0)`，绝不伪装成 100%。

### 输出

默认目录：`analyze_results/compare_replace_pairs/<YYYYmmdd_HHMMSS>/`。显式 `--output-dir` 也必须是尚不存在的目录。

```text
<输出目录>/
  summary.md
  01_run_a__vs__02_run_b.csv
  ...
```

- **两两 CSV**：共同项按左文件顺序，随后仅左、仅右；保留两份文件的全部导出字段，再加比较结果和逐字段变化标志。`左/右` 指不同结果文件，`A/B` 指句对的原句/改写侧，例如 `左B判定`、`右B判定`。`比较结果=相同` 仅指主三项一致，辅助变化要看“变化字段”和对应标志。
- **`summary.md`**：输入数量、两侧 `true/false/未判定`、状态和检查项分布、主一致性矩阵、逐字段变化/布尔一致率、状态转移、按替换组合的统计。
- 使用同目录暂存区，独占创建目标目录后移动文件，`summary.md` 最后作为完成标志。可捕获的写入错误会清理本次输出；强制终止可能留下无 `summary.md` 的不完整目录。

### 参数与退出码

| 参数 | 说明 |
| --- | --- |
| `INPUT ...` | 至少两个 replace JSONL / 句对导出 CSV，可混用格式 |
| `-o, --output-dir DIR` | 尚不存在的输出目录 |
| `--max-files N` | 最多加载的文件数，默认 20；`0` 不限制 |
| `--progress-every N` | 每 N 条句对显示读取进度，默认 50000；`0` 关闭 |

- `0`：所有文件对均有共同 key。
- `1`：至少一对无共同 key；其他报告仍生成。判定不同不算执行错误。
- `2`：输入/输出错误（文件/目录、格式、重复 key、损坏 JSON/CSV、输出目录冲突等）。

常驻内存与所有输入句对投影之和成正比，报告大小和比较次数为 `O(N²)`。

---

## 输入保护与排错

遇到以下情况都会报错，并给出文件名和行号（CSV 用物理行号）：

- 缺失或重复 `candidate_key`；
- 把 extract 原句 JSONL 交给它（格式不对）；
- 未知 schema、非法布尔值、损坏的 JSON/CSV；
- 关注词与切片/替换词不一致；
- CSV 新旧表头混用，或旧表头只出现一半。

**特别提醒**：不要把旧工具错误导出的 replace 逐词 CSV 交给这个工具，那类文件已经丢掉 B 侧信息，无法补救；请回到原始 replace JSONL 重新导出句对 CSV。
