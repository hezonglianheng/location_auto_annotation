# replace：替换目标词并生成句对

本模块把 `extract` 提取出的原句变成一对“**原句 A＋替换句 B**”：在原句的目标词位置按规则机械替换一个词，保留 A 侧已有证据，再检查 B 侧是否通顺、是否仍表达有效空间义，供下一步 `annotate` 做同义与语义标注。

这里的替换是**规则驱动的机械替换**，不是让模型自由改写整句话；两侧检查也不负责判定它们是否同义，同义关系由 `annotate` 判断。每条候选只替换一个 token 位置，一个原句的多个目标词位置分别展开。

[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [上一步：extract](../extract/README.md) · [下一步：annotate](../annotate/README.md) · [replace 离线工具](../analyze_tools/replace/README.md)

## 主要功能

- 从原句中定位目标词，复用已有筛选证据，必要时调用模型补筛。
- 按 `alter_rules.json5` 的 `words → replacements` 规则生成候选句，**每条候选只替换一个 token 位置**。
- 复用 A 侧判定，调用大语言模型（LLM）检查 B 侧的句法语义与空间义，保存两侧证据与稳定的句对标识。
- 支持顺序、随机、按主关注词比例以及按参考文件对齐的抽样，并支持限额与复现种子。
- 输出完整候选句对（包括失败或未判定候选）与替换日志，便于审查、补判和重跑。

## 实现流程

```text
extract 原句 JSONL
  → 选择可用原句与目标词位置
  → 复用原句判定，缺失/未判定时补筛
  → 按替换规则展开候选（每个词位分别展开）
  → 检查替换句 B 侧并汇总句对状态
  → 句对 JSONL + 替换日志
```

1. **读取与抽样**：分批读取原句。随机和比例抽样先计数再选择，避免为抽样把整个大文件装进内存；同一输入与种子可复现，结果与 `--chunk-size` 批次大小无关。
2. **确认原句可用**：按目标词位置读取已有筛选证据；没有完整判定（例如只有 `no_llm` 或旧记录缺失）时，复用 `extract` 的筛选器补判。未通过的目标词不生成候选。`--corpus-type` 与 v3 记录的 `kind` 不一致时直接报错。
3. **展开替换**：按 `alter_rules.json5` 的 `words → replacements` 映射生成句对。一个原句的多个词位分别展开，不组合修改多个位置，也不重新运行句法分析；机械替换后原位置的词性、lemma 与语义证据会被标为不可信（`semantic_reverified=false` 等）。即使某位置被筛掉，它仍占用原候选序号，避免 `candidate_key` 的目标位置段串位。
4. **检查 B 侧并写出**：沿用 A 侧证据，对 B 侧重新做句法语义与空间义检查；逐条写入候选句对，包括检查失败或未判定的候选，便于审查。B 侧检查前会先校验原文、切片与替换位置一致，矛盾立即停止，不会带着错位去调模型。

`PairPreparer`（`replace/sentence_replace.py`）负责上述准备过程；实际替换复用 `annotate.spatial_agents.AlterAgent` 的本地规则逻辑，双侧检查复用 `extract.llm_screen.sentence_screening.SentenceScreener`。机械替换本身不调用模型。

## 输入与输出

### 输入

输入是 [`extract`](../extract/README.md) 输出的原句 JSONL：

- **v3 记录**：按 `candidates[]` 中前序阶段通过且 `screening.status` 为 `pass`/`no_llm` 的位置展开（`role_extract` 与 `lexeme_check` 都须为 `pass`，带 `migration.incomplete=true` 的候选会被排除）。`pass` 位置直接复用证据；`no_llm` 位置在启用模型时补筛，在 `--no-llm` 下不会自动变成合格 verdict。
- **旧格式（v2/legacy）**：仍按原有筛选证据读取，可用 `true`/`no_llm` 位置。
- 不能直接传入普通文章或已经生成的句对；检测到输入含 `pair_schema_version` 会报错并提示交给 `annotate`。
- 同一输入文件中的记录须格式兼容；v3 记录会校验候选结构，`kind` 与本次 `--corpus-type` 不同会明确报错。句子 token 列表形状不合法的记录会跳过并计入 `bad_record`。

**原文与空白的处理**：v3 记录同时带 `sentence`（保留空白的原文）与 `tokens`（非空白 token），`candidates[].span` 是原文字符区间。替换与筛选提示都优先使用原文：`pair.a/b.sentence` 仍是 `join_slice(slice)` 的字符串、`slice` 仍是 token 列表，原文另存在顶层 `raw_sentence` / `replacement_raw_sentence`；B 侧原文由 A 原文在目标 span 处替换生成。旧记录没有这两个字段时按 `join_slice(tokens)` 回退；**有原文却定位不到目标词**（`span`/word 与原文不一致）会明确报错，不会静默拼一句无空白文本给模型。

### 输出

每一行一个候选句对，契约版本为 `pair_schema_version="1.0"`。

| 字段 | 含义 |
| --- | --- |
| `pair_schema_version` | 句对契约版本，固定 `"1.0"` |
| `candidate_key` | 用于跨步骤对齐句对的稳定标识（由句子标识、目标词位置与替换词生成） |
| `corpus_type`、`candidate` | 语料类型；`candidate` 记录替换词、词位及候选编号（`index` / `total`）等 |
| `focus_word`、`focus_word_b` | A/B 两侧关注的目标词，含 `index`、`word`、可能的 `span` 与角色证据 |
| `pair.a`、`pair.b` | 两侧文本、token 切片和空间角色；`sentence` 为拼接字符串（无空白）、`slice` 为 token 列表，`grounding` 为空间角色证据，`alter` 记录 B 侧替换信息 |
| `raw_sentence`、`replacement_raw_sentence` | A/B 两侧保留空白的原文；旧记录没有这两个字段 |
| `pair_screening.a`、`pair_screening.b` | 两侧检查证据，B 侧含补筛结果 |
| `pair_screening.status` | 句对的汇总检查状态 |

`corpus_pairs.is_prepared_pair` 会复核切片与单位置替换关系：要求 `pair_schema_version="1.0"`、`corpus_type` 合法、汇总状态为 `true`、两侧 verdict 均明确通过、关注词下标与 token 对应、`pair.a/b` 的 token 序列仅目标位置不同且替换词匹配 `candidate.replacement`、`sentence` 等于 `join_slice(slice)`。句对带 raw 时还核对「B 原文 = A 原文在 focus span 处替换」以及两侧非目标部分是否一致；没有 raw 的旧句对不受这条新增校验影响。任何一项 raw 矛盾都会被拒绝。

汇总状态 `pair_screening.status` 取值 `true`、`false`、`error`、`limit`、`no_llm`，优先级依次为 `error` > `limit` > `no_llm` > `false` > `true`。**输出文件不是纯合格集**：失败、出错、限额跳过和未检查的候选都会落盘供审查；下游还会复核两侧判定、词位、切片、单位置替换关系与原文一致性，不能只看行级 `status`。

默认输出为项目根目录 `results/location_pairs.jsonl`（`localization`）或 `results/direction_pairs.jsonl`，自定义配置目录为 `results/<目录名>_pairs.jsonl`。输出父目录不存在会自动创建；日志默认写入项目根目录 `log/`（不存在也会自动创建）。

## 使用示例

先完成[环境与模型配置](../../README.md#快速安装)。以下命令在**仓库根目录、已激活的虚拟环境**中执行；`my-model` 是已配置的模型键（省略 `--model` 时默认 `deepseek-flash`），`results/` 下的输入需先由上游 `extract` 生成，输出由本模块创建。

```bash
# 从方位词原句生成句对（默认语料类型 localization）
python -m replace --corpus results/location_corpus.jsonl --corpus-type localization --model my-model --out-file results/location_pairs.jsonl

# 捷径：localization 是默认类型，--out-file 省略时写 results/location_pairs.jsonl
python -m replace --corpus results/location_corpus.jsonl --model my-model

# 趋向动词需显式指定 direction，并确认替换规则已配置
python -m replace --corpus results/direction_corpus.jsonl --corpus-type direction --model my-model --out-file results/direction_pairs.jsonl

# 随机选择最多 100 条可用原句，写入另一份输出
python -m replace --corpus results/location_corpus.jsonl --corpus-type localization --model my-model --limit 100 --limit-mode random --seed 0 --out-file results/location_pairs_sample.jsonl

# 按已筛选文件逐条对回源语料（自动进入 aligned 模式）
python -m replace --corpus results/location_corpus.jsonl --reference-file results/filtered.jsonl --out-file results/location_pairs_aligned.jsonl

# 查看完整参数
python -m replace --help
```

### 常用参数

| 参数 | 用途与默认值 |
| --- | --- |
| `--corpus` | 提取阶段的原句 JSONL，必填；不能已经是句对 |
| `--corpus-type` | 语料类型对应配置目录名：`localization`（默认；兼容别名 `loc`/`localization`/`location`/`方位词`）或 `direction`（兼容别名 `dir`/`direction`/`direction_verb`/`趋向动词`），也可填 `config_files/` 下自定义目录名；英文别名不区分大小写。决定读取 `config_files/<目录>/` 下的 `alter_rules.json5` 与 `extract`/`annotate` 检查材料，以及默认输出文件名 |
| `--out-file` | 句对 JSONL；默认项目根目录 `results/` 下：`localization` 为 `location_pairs.jsonl`，`direction` 为 `direction_pairs.jsonl`，自定义目录为 `<目录名>_pairs.jsonl` |
| `--alter-rules` | 覆盖本语料类型的机械替换规则表；省略时读取 `config_files/<配置目录>/alter_rules.json5` |
| `--model` | 原句补筛与替换句检查使用的模型配置键（`model_config/models.json` 里的键），默认 `deepseek-flash` |
| `--workers` | 并发检查数；不传时用模型配置 `screen_workers`，再回退到全局默认 `8` |
| `--batch-size` | 每次 LLM 请求放入多少条判定项；不传时用模型配置 `screen_batch_size`，再回退到全局默认 `20` |
| `--chunk-size` | 每批读入多少条原句，默认 `100` |
| `--limit` | 只把最多 X 条可用原句送入替换（必须 > 0）；不传则处理全部语料。可用原句指 `true`/`no_llm` 且句子形状合法的记录，坏记录与不可判定记录不占名额；`aligned` + `--reference-level verdict` 时 X 表示最多展开多少个 verdict |
| `--limit-mode` | `--limit` 的抽取方式：`sequential`（默认，按文件顺序取前 X 条）、`random`（从全部可用原句随机抽 X 条）、`proportional`（在带本类关注词的可用原句中按主关注词比例分配 X 条，配额描述选中记录的分层，句内其他位置仍会展开）、`aligned`（按 `--reference-file` 逐条对回源语料）。除 `aligned`（由 `--reference-file` 自动启用）外，必须同时给出 `--limit` |
| `--seed` | `random`/`proportional` 的随机种子，默认 `0`；同一份语料与种子可复现同一批记录。仅与 `--limit` 一起使用；`aligned` 不使用随机种子。非负整数 |
| `--reference-file` | 已筛选文件（JSONL）：按行号/句子内容把它逐条对回 `--corpus`。给出后自动进入 `aligned` 模式；`--limit` 可省略（全部对齐），给了则只取源文件顺序的前 X 条。不能与 `--seed` 或非 `aligned` 的 `--limit-mode` 同时使用 |
| `--reference-level` | aligned reference 的采样单位：`record`（默认，整条源记录，保持旧行为）或 `verdict`（按单个目标词位置采样，并把源记录裁剪成只含该 verdict 的副本）。只在给出 `--reference-file` 时有效 |
| `--log-dir` | 替换日志目录；默认项目根目录下的 `log/`（不存在会自动创建） |
| `--no-llm` | 不调用模型；未检查的句对状态为 `no_llm`，不可进入标注 |
| `--overwrite` | 允许覆盖已存在的输出句对文件（默认拒绝）；不会覆盖输入文件、参考文件或配置材料 |

### 抽样模式怎么选

- **`sequential`（默认）**：按源文件顺序取前 X 条可用原句，适合小规模试跑或稳定复现的固定切片。必须配 `--limit`。
- **`random`**：先计数再从全部可用原句中随机抽 X 条；固定输入、`--limit` 与 `--seed` 可复现。先额外扫描一遍做计数，不把大语料整体读入内存。
- **`proportional`**：只在带本类关注词的可用原句中抽样，按主关注词的规模比例分配 X 条配额，照顾词频分布；配额只决定选中哪些原句，句内其他可用目标词位置仍会照常展开。同样支持 `--seed`，且与 `--chunk-size` 无关。
- **`aligned`**：提供 `--reference-file` 后自动启用，按参考文件逐行对回源语料，不能同时指定 `--seed` 或 `sequential`/`random`/`proportional`；单独给 `--limit-mode aligned` 而不给 `--reference-file` 会报错。参考文件中找不到或源语料状态不可用（`false`/`error`/`limit`/`skip` 等）的行会跳过，并在结束时由控制台和日志汇总；同一个 verdict 一对多、一条源记录对多条 reference 等歧义仍会报错。`--reference-level verdict` 下同一句的多个目标位置可以并存，同一句的多个 verdict 会展开成多条记录；`record` 级跳过整条不可用记录，`verdict` 级只跳过不可用的目标 verdict，同一记录中其他可用 verdict 仍保留。

`--limit` 必须大于 0，省略时处理全部可用输入；一般按**送入替换的可用原句数**计数，不是最终句对数。唯一例外是 `aligned` 配合 `--reference-level verdict`，此时按展开的目标词 verdict 数计数；`aligned` + `record` 下若给 `--limit`，只取源文件顺序的前 X 条可用记录。

## 失败、重跑与覆盖保护

- **默认拒绝覆盖**：输出路径已存在且未加 `--overwrite` 时，程序抛出 `FileExistsError` 并保留旧文件；加上 `--overwrite` 才允许替换输出。写入采用原子写入，正常完成才会替换目标文件，异常中断不会把半截结果冒充成品。
- **输入永远受保护**：即使使用 `--overwrite`，也不允许覆盖 `--corpus`、`--reference-file`、本次读取的配置目录材料（`config.json5`、`alter_rules.json5`、`extract/` 配置、`extractable.txt`）、提示语、模型配置或密钥文件；输出路径与这些材料冲突会在启动前被拒绝。
- **`--no-llm` 的产物限制**：`--no-llm` 不会把未检查的数据变成合格句对；缺失或 `no_llm` 的原句位置不会被当作 `true` 复用，缺少可复用合格判定时甚至可能无法生成候选。若原句已有可用 `true` 判定，仍可生成句对，但 B 侧会是 `no_llm`，汇总状态不会是 `true`，不能进入 `annotate`。需要合格句对时请启用模型，或先用 `extract.llm_screen.rescreen` 补筛原句。
- **趋向动词默认规则为空**：`config_files/direction/alter_rules.json5` 默认 `groups` 为空，需要先填写规则或传入 `--alter-rules`；空规则不会自动生成候选，**“没有候选”不等于完成了有效语料构建**。替换规则以 `--alter-rules` 覆盖时请确认 `words` 与 `replacements` 非空、无重复，否则规则校验会报错。
- **模型补筛与失败处理**：原句缺失判定或只有 `no_llm` 且启用模型时会先补筛；模型调用失败会落在 `error`/`limit` 状态并保留在输出里，不阻塞其他候选。若带 `local_service` 的本地模型服务未启动，会在启动时拉起并在退出（含异常/Ctrl-C）时只关闭自己拉起的服务，详见[本地模型服务接入说明](../model_config/LOCAL_MODEL_SERVICE.md)。
- **抽样与对齐排错**：`--limit-mode` 或 `--seed` 单独出现而没有 `--limit` 会报错；`--reference-level` 没有 `--reference-file` 会报错；`--reference-file` 与 `--seed` 或非 aligned 模式互斥。aligned 有跳过项时查看控制台汇总与日志中的未匹配原因、状态计数；若报一对多歧义，需要先清理参考文件中的重复/冲突条目。
- **原文不一致报错**：若提示“原文与 slice/替换位置不一致”或目标词无法在原文中定位，说明 v3 的 `raw_sentence`、`tokens` 与 `candidates[].span`/`index` 不同源，通常来自手工拼接或混用新旧分词结果；请重新从原文运行 `extract`，不要手工改 span 绕过校验。
- **日志与下游**：替换日志默认写入 `log/`，包含各状态计数、补筛统计；`aligned` 的遗漏与歧义也会汇总。结果可用 [replace 离线工具](../analyze_tools/replace/README.md) 导出 CSV、比较差异；只有通过 `pair_screening.status="true"` 且复核 `is_prepared_pair` 的句对才适合交给 [annotate](../annotate/README.md) 继续处理。

## 开发与扩展

对外配置与提示词：

- 机械替换规则位于 `../../config_files/localization/alter_rules.json5` 和 `../../config_files/direction/alter_rules.json5`；配置目录通用元数据与检查材料见[配置文件说明](../config_files/README.md)、[`role_lexeme` 指南](../config_files/role_lexeme.md) 和 [`system_prompt` 说明](../system_prompt/README.md)。
- 每条规则由 `groups: [{"words": [...], "replacements": [...]}, ...]` 组成；`words` 是本类关注词，`replacements` 是替换候选，可排除同形词。注意规则只替换该位置 `index` 对应的单个 token，不重跑句法分析；替换后若破坏原搭配，由 B 侧模型检查负责筛出。
- 上游提取接口与状态契约见 [extract 文档](../extract/README.md)；下游标注与阶段编排见 [annotate 文档](../annotate/README.md) 与 [pipeline 文档](../pipeline/README.md)。

核心实现入口：

| 文件 | 负责什么 |
| --- | --- |
| [`replace/cli.py`](../../replace/cli.py) | 参数解析、类型别名、抽样组合校验与轻量 `--help` |
| [`replace/sentence_replace.py`](../../replace/sentence_replace.py) | `PairPreparer`、候选展开、B 侧补筛、双侧检查、原子写出与输入保护 |
| [`replace/corpus_pairs.py`](../../replace/corpus_pairs.py) | 1.0 句对契约、汇总状态、`is_prepared_pair` 与 raw 一致性校验 |
| [`replace/limit_sampler.py`](../../replace/limit_sampler.py) | 顺序、随机、比例与参考对齐抽样 |
| [`replace/replacement_log.py`](../../replace/replacement_log.py) | 替换数量、筛选统计、对齐遗漏日志 |

共享实现见 [`extract/llm_screen/sentence_screening.py`](../../extract/llm_screen/sentence_screening.py) 与 [`annotate/spatial_agents.py`](../../annotate/spatial_agents.py)；候选准入与 v3 投影见 [`extract/records.py`](../../extract/records.py) 与 [`utils/corpus/spatial_records.py`](../../utils/corpus/spatial_records.py)。
