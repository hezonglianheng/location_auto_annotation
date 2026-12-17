# annotate：给合格句对加上空间语义“身份证”

`annotate` 是流水线的第三站。它接过 [`replace`](../replace/README.md) 已经检查合格的句对，请模型或本地规则回答三件事：两侧各有哪些空间特征？各自落在哪个空间图式里？这对句子能不能描述同一个空间场景？它也能让多个模型独立作答，再按权重投票。

一句话划清边界：**正式标注只消费合格句对，不会重新切句、替换、补筛或准备句法证据**。这些活儿属于 [`extract`](../extract/README.md) 和 [`replace`](../replace/README.md)。想先看标注结果长什么样，可以交给 [annotate 离线分析工具](../analyze_tools/annotate/README.md)；想把标注当参考答案去考模型，请去 [`evaluate`](../evaluate/README.md)。

[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [上一步：replace](../replace/README.md) · [下一步：evaluate](../evaluate/README.md) · [annotate 离线分析工具](../analyze_tools/annotate/README.md)

## 主要功能

- **三条正式链路**：`pair` 分步标注、`synonym` 直接判断同义、`all_in_one` 一次完整标注。
- **本地表优先**：把规则引擎、本地图式表和判定表放在前面，让模型只在需要时兜底；查表结论与模型结论都会留下来源。
- **多模型投票**：多个模型独立处理同一批句对，再按 `voting_weight` 加权投票，不必跨模型拼接特征或图式。
- **限额与可复现抽样**：顺序、随机、按无向关注词对比例、按参考文件对齐四种模式；支持 `--seed` 复现。
- **完整运行账本**：JSONL、CSV、`.summary.json`、`log/` 日志、请求预算、结构化输出补发、同步/原生 Batch 缓存和断点续跑。
- **数据准入契约**：每条结果都带 `admission.is_admitted` 与逐维度结论，把“流程跑完了”和“这条数据能入库”分开。

## 实现流程

```text
replace 句对 JSONL（pair_schema_version = "1.0"）
  → 流式校验合格句对、按 limit/offset 抽样
  → 选择标注图（pair / synonym / all_in_one）
  → 单模型执行；或各模型独立执行后加权投票
  → 按维度计算数据准入 admission
  → 按原始行序写出 JSONL / CSV / .summary.json
```

这里的“图”就是一组由 LangGraph 串起来的处理步骤。共同执行框架把参数解析、调度、并发、缓存、日志、结果写出和统计都包好了，三条正式链路只负责各自的步骤连接与业务判断。

### 三条正式链路

| `--graph` | 做什么 | 默认 `--limit` | 本地表怎么参与 |
| --- | --- | ---: | --- |
| `pair`（默认） | 两侧特征抽取 → 两侧图式匹配 → 同义判断 | 100 | 图式先按关注词收窄再查表；判定表优先，未得到直接结论时调用模型兜底 |
| `synonym` | 直接判断两句是否同义 | 100 | 不读特征、图式、判定表；不要求特征和图式证据 |
| `all_in_one` | 一次模型响应给出两侧特征、图式与同义关系，再做本地解析 | 1 | 模型返回后仍优先采用本地图式表、判定表的直接结论 |

几个容易混淆的小词：

- **特征**：描述空间场景的属性，比如范围、竖直方向、水平位置、距离。
- **图式**：结合关注词和特征匹配出来的空间关系分类。
- **`not_applicable`**：`synonym` 不抽特征、不查图式，所以它的 `admission.features` 与 `admission.schema` 是 `not_applicable`，不是失败。

`--limit` 的规则要特别记牢：

- 正式图（`pair` / `synonym` / `all_in_one`）的 `--limit` **必须大于 0**，传 `0` 或负数会被参数解析直接拒绝。
- 省略 `--limit` 时按上表默认值：`pair=100`、`synonym=100`、`all_in_one=1`。可用数量不足时会提示实际只选中了多少条。
- 给出 `--reference-file` 会自动进入 `aligned` 模式；此时省略 `--limit` 表示对齐参考文件里的**全部**句对，不会被图的默认 `limit` 截断。
- 诊断图 `single` / `alter_check` 保留旧行为：`limit <= 0` 返回空列表。

### 正式图与诊断图

| | 正式图：`pair` / `synonym` / `all_in_one` | 诊断图：`single` / `alter_check` |
| --- | --- | --- |
| 输入 | [`replace`](../replace/README.md) 产出的 1.0 句对 JSONL | 原句 JSONL（来自 [`extract`](../extract/README.md)），字段要求不同 |
| 用途 | 正式句对标注，结果可交给评测与下游分析 | 调试单句抽取链路、检查改写规则是否合理 |
| 产物 | `schema_version="1.3"`，带准入契约，默认导出 CSV | 诊断记录，不导出正式成对 CSV，不是正式 1.3 句对标注 |
| 抽样 | 支持 `--limit-mode`、`--seed`、`--reference-file` | 不支持这些抽样参数 |
| 离线预览 | 支持 `--print-prompt` | 不支持 |
| 流水线 | 可由 [`pipeline.py`](../pipeline/README.md) 编排 | **不**由 `pipeline.py` 编排，只能独立运行 |
| 额外参数 | `--alter-rules` 会报错，替换应传给 `replace` | `alter_check` 可用 `--alter-rules` 指定改写规则 |

诊断图示例：

```bash
# 单句抽取诊断：读原句 JSONL，不改写、不判定同义
python -m annotate --graph single --corpus results/location_corpus.jsonl --corpus-type localization --model my-model --limit 5 --batch off

# 改写检查诊断：看原句与改写句各自是否通顺
python -m annotate --graph alter_check --corpus results/location_corpus.jsonl --corpus-type localization --model my-model --alter-rules config_files/localization/alter_rules.json5 --limit 5 --batch off
```

> 诊断图的结果**不要**当成正式标注喂给 `evaluate`，也不要指望 `--reference-file` 去对齐它。

## 输入与输出契约

### 输入：合格句对

正式图读取 `replace` 生成的 `pair_schema_version="1.0"` 句对 JSONL。标注前会再次复核，不只信任行级 `pair_screening.status=true`：

- 两侧逐位置判定确实通过（`pair_screening.a/b` 的 verdict 校验）；
- 关注词下标、词形与两侧 token 切片对得上；
- `pair.a/b.slice` 只有目标位置不同，且替换词与 `candidate.replacement` 一致；
- 带原文的记录还会核对 `raw_sentence` / `replacement_raw_sentence` 与切片的原文一致性，原文对不上会拒绝而不是静默拼接；
- 句对的 `corpus_type` 必须与本次 `--corpus-type` 一致，拿另一组配置表标注会直接报错。

只有合格句对进入 `--limit` 计数；损坏或两侧检查未通过的句对会被跳过并计数。遇到不是句对的行（没有 `pair_schema_version`）会报错并提示先运行 `python replace`。

模型输入优先使用保留原文空白与标点的顶层 `raw_sentence` / `replacement_raw_sentence`；旧句对没有 raw 时才回退到 `pair.a/b.sentence`（即 `join_slice(slice)`）。`pair.a/b.slice` 仍然保留为 token 列表。改写句侧关注词是替换后的词，不是原句里的关注词。

`--corpus-type` 默认 `localization`（方位词，兼容别名 `方位词` / `location` / `loc`），趋向动词要显式传 `direction`（兼容别名 `趋向动词` / `dir` / `direction_verb`），也可以填 `config_files/` 下的自定义目录名。**类型只由 `--corpus-type` 决定，不按语料文件名猜测**；文件名看起来像另一类时会提醒，但不会替你改。

不传 `--corpus` 时，正式图默认读 `results/` 下按配置目录生成的句对文件：`localization` → `results/location_pairs.jsonl`，`direction` → `results/direction_pairs.jsonl`，自定义目录 → `results/<目录名>_pairs.jsonl`。

### 抽样：四种 `--limit-mode`

`--offset` 默认 0，按过滤后可用于判定的句对计数，先跳过再抽样。`--seed` 默认 0，只影响 `random` / `proportional`，且只能配合 `--limit` 使用；`aligned` 不使用随机种子。

| 模式 | 怎么选 | 适用场景 |
| --- | --- | --- |
| `sequential`（默认） | 按文件顺序取前 X 条，读够即停 | 小规模试跑、固定切片 |
| `random` | 从全部合格句对等概率无放回抽 X 条 | 需要随机样本且可复现 |
| `proportional` | 按无向关注词对分层，最大余数法分配配额；`上-下` 与 `下-上` 视为同一层；缺一侧关注词的句对不占配额 | 希望样本覆盖不同关注词组合 |
| `aligned` | 读一份 `annotate` 结果 JSONL，按 `candidate_key`（缺失时用 `sentence_id` + 位置/替换词重算）逐条对回当前句对；找不到或一对多直接报错 | 只重跑上一轮选中的那批句对 |

给出 `--reference-file` 会自动启用 `aligned`；显式写 `--limit-mode aligned` 却不给 `--reference-file` 会报错。`--reference-file` 不能和 `--seed` 或非 `aligned` 的 `--limit-mode` 同用。

### 输出：文件、字段与稳定身份

**默认落盘位置**（当前 CLI 与执行代码的共同口径）：

- 指定 `--out-file` 时直接写该路径，优先于 `--out-dir`。
- 未指定 `--out-file` 时写到 `--out-dir`（默认项目根目录 `results/`）下按配置目录生成的默认文件名：
  - `localization` → `location_annotated.jsonl`
  - `direction` → `direction_annotated.jsonl`
  - 自定义目录 → `<目录名>_annotated.jsonl`
- 单模型直接写最终 JSONL；多模型投票时最终 JSONL 写投票汇总，各模型原始 JSONL 另存到同目录的 `<最终文件主名>.models/00_<模型>.jsonl`、`01_<模型>.jsonl`……（序号按传入顺序，模型名会做文件名安全清洗，避免同名覆盖）。
- 默认在同目录另导一份同名 `.csv`（行序与最终 JSONL 一致，方便 Excel 查看）；`--no-pairs-csv` 可关闭。诊断图不导出这份 CSV。
- 另写同名 `.summary.json`，记录运行配置、筛选统计、各维度准入计数、投票统计、Batch/同步缓存摘要以及 agent 日志路径。
- Agent 执行日志默认写到项目根目录 `log/annotate-log-*.log` 与配套 `.jsonl`，具体路径会记进 `.summary.json`。
- `--batch-cache` 默认是 `<输出 JSONL>.batch-cache.jsonl`；可选的 `--sync-cache` sidecar 只有显式指定时才写。
- 输出默认拒绝覆盖已有文件（包括 CSV、summary、多模型原始文件和缓存附属路径）；确认要覆盖时加 `--overwrite`。输入、配置材料和输出指向同一文件或硬链接也会在写盘前拒绝。

> 小提示：`--list-graphs` 的输出里仍能看到“产出：results/<prefix>/”这样的历史前缀展示；实际默认落盘位置以 `--out-file` / `--out-dir` 和上面这份默认文件名规则为准，也可以直接看 `python -m annotate --help`。

正式结果每条记录的 `schema_version="1.3"`，`annotation_mode` 标明来源链路（`pair` / `synonym` / `all_in_one`）。主要字段：

| 信息 | 主要字段 |
| --- | --- |
| 稳定身份与来源 | `sentence_id`、`candidate_key`、`content_hash`、`source`（源文件、来源文档编号、源行号、原文区间等） |
| 本次运行内的位置号 | `id`（四段式：`来源文档编号-源行号-第几个目标词位置-该位置第几个替换句`）、`line_no`、`candidate` |
| 句对与关注词 | `pair.a/b`（`sentence`、`slice`、`grounding`、`alter`）、`focus_word`、`focus_word_b`、`raw_sentence` / `replacement_raw_sentence` |
| 流程状态 | `status`、`stage`、`status_reason`、`context.history` |
| 两侧语义与判断 | `features`、`features_source`、`features_detail`、`schema`、`judgement`（`same_meaning` 为真正的布尔值或 `null`，另有 `source` / `lookup` / `reason`） |
| 结果是否可采用 | `admission.is_admitted`、`admission.review_required`、逐维度取值、`admission.reasons` |
| 多模型结论 | `voting`、`voting_label`、`model_name="voting"` |
| `all_in_one` 专属诊断 | `all_in_one`（请求/调用次数与错误信息，不据此推算真实费用） |

**跨文件对账请用 `sentence_id` / `candidate_key`，不要用 `id`**。`id` 的前两段来自本次输入的文档编号与行号，`--offset` 从中间起跑会重排，只保证同一次跑批输入内可定位；`sentence_id` 和 `candidate_key` 才是与文件顺序无关的稳定身份。`candidate_key` 也是 `--reference-file` 对齐和离线工具比较的默认依据。

### 准入契约：`admission.is_admitted` 怎么看

`status=ok` 只说明“流程跑完了”，**不代表这条数据可以正式采用**。真正决定能否入库的是 `admission.is_admitted`。准入把证据拆成五个维度：

| 维度 | 什么算“已确认” | 说明 |
| --- | --- | --- |
| `reality` | `confirmed` | 原句关注词被确认是现实空间用法；`unknown` 表示没判出来，不是“非空间” |
| `fluency` | `confirmed` | 两侧句子都被确认通顺 |
| `features` | `confirmed` | 两侧特征都抽到了；`failed` 是特征执行出错，`unknown` 可能是未调用模型等 |
| `schema` | `configured` 或 `llm` | 图式来自配置表或模型；模型自由命名合法图式也算 `llm` |
| `judgement` | `table` 或 `llm` | 同义结论来自判定表或模型；没有有效 `same_meaning` 就不是有效结论 |

- `is_admitted=true` 要求所有适用维度都取得实质结论。**它只看“有没有确认”，不看结论是“同义”还是“不同义”**：明确判为不同义也是研究需要的负例，照样可以准入；被挡下的是“根本没判出来”的记录。
- `synonym` 不要求特征和图式，这两个维度为 `not_applicable`，只检查 `reality`、`fluency` 和有效的模型 `judgement`。
- `review_required=true` 标出应当人工复核的记录：通常是流程已跑完（`status` 以 `ok` 开头）但有维度是 `unknown` / `failed`，或投票不完整、平票、无有效票导致不予准入。
- `admission.reasons` 列出具体卡住的维度或投票原因；`admission.source` 记录最终判断来源。
- 预算耗尽、模型调用失败、提示语为空、`--no-llm` 没有补造语义证据等情况，都可能出现 `status=ok` 或流程完成但准入不通过，需要看逐维度结果。

## 使用示例

先完成[环境与模型配置](../../README.md#快速安装)。以下命令都从**仓库根目录、已激活的虚拟环境**执行；`my-model`、`model-a`、`model-b` 是 `model_config/models.json` 里配置的模型键，`results/` 下的输入需由上游生成，输出路径按需替换。运行真实模型可能产生费用，跑之前先确认预算和模型键。

```bash
# 分步标注最多 100 个合格句对（也可省略 --limit，pair 默认就是 100）
python -m annotate --graph pair --corpus results/location_pairs.jsonl --corpus-type localization --model my-model --limit 100 --batch off --out-file results/location_annotated.jsonl

# 直接判断同义，最多 100 条
python -m annotate --graph synonym --corpus results/location_pairs.jsonl --corpus-type localization --model my-model --limit 100 --batch off --out-file results/location_synonym.jsonl

# 单次完整标注，默认只处理 1 条，所以这里显式给 5
python -m annotate --graph all_in_one --corpus results/location_pairs.jsonl --corpus-type localization --model my-model --limit 5 --batch off --out-file results/location_all_in_one.jsonl

# 两个模型独立跑同义判断，再按 voting_weight 加权投票
python -m annotate --graph synonym --corpus results/location_pairs.jsonl --corpus-type localization --models model-a model-b --limit 100 --batch off --out-file results/location_vote.jsonl

# 趋向动词必须显式指定配置目录；跑之前确认 alter_rules 与 annotate 表已补齐
python -m annotate --corpus results/direction_pairs.jsonl --corpus-type direction --model my-model --limit 20 --batch off --out-file results/direction_annotated.jsonl

# 随机抽样并固定种子，方便复现
python -m annotate --corpus results/location_pairs.jsonl --corpus-type localization --model my-model --limit 200 --limit-mode random --seed 0 --batch off --out-file results/location_random.jsonl

# 按既有 annotate 结果逐条对齐重跑（省略 --limit 表示对齐全部句对）
python -m annotate --corpus results/location_pairs.jsonl --corpus-type localization --model my-model --reference-file results/location_annotated.jsonl --batch off --out-file results/location_rerun.jsonl

# 不调用模型：只读取合格句对、跑本地查表并落盘（结果不能当作完整语义证据）
python -m annotate --corpus results/location_pairs.jsonl --corpus-type localization --no-llm --limit 5 --batch off --out-file results/location_table_only.jsonl

# 离线预览提示词，不读密钥、不调用模型、不写日志或输出
python -m annotate --graph all_in_one --corpus results/location_pairs.jsonl --corpus-type localization --print-prompt

# 查看可用图与完整参数
python -m annotate --list-graphs
python -m annotate --help
```

多模型示例中，`results/location_vote.jsonl` 是最终投票结果，各模型原始结果是同目录 `results/location_vote.models/00_model-a.jsonl` 与 `01_model-b.jsonl`。

### 常用参数

| 参数 | 用途与默认值 |
| --- | --- |
| `--graph` | 选图：`pair`（默认）、`synonym`、`all_in_one`，或诊断图 `single`、`alter_check` |
| `--engine` | 兼容旧命令：`staged` 默认 `pair`，`all-in-one` 映射为 `--graph all_in_one`；不能与相反图组合（例如 `--engine staged --graph all_in_one` 报错） |
| `--corpus` / `--corpus-type` | 输入 JSONL；配置目录名或旧别名，默认 `localization`，不从文件名推断 |
| `--alter-rules` | 仅诊断图 `alter_check` 使用；正式图传它会报错，替换规则应交给 `replace` |
| `--limit` / `--offset` | 最多处理多少条合格句对、跳过前多少条；正式图省略按图默认（`pair=100`、`synonym=100`、`all_in_one=1`），禁传 `0`；`aligned` 省略为全量 |
| `--limit-mode` / `--seed` | `sequential` / `random` / `proportional` / `aligned`；后三种与 `replace` 同名模式口径一致；随机种子默认 0 |
| `--reference-file` | 一份 annotate 结果 JSONL，按 `candidate_key` 对齐当前句对并自动进入 `aligned`；找不到或一对多报错；不能配 `--seed` 或非 `aligned` 模式 |
| `--model` / `--models` | 单模型或多模型，二者互斥；`--model` 默认 `deepseek-flash`；`--models A` 等价于 `--model A`；`--models A B ...` 启用投票；配置键来自 `model_config/models.json` |
| `--model-workers` | 多模型同时跑几个，默认 0 = 全部并行；每个模型内部仍按 `--workers` 并发 |
| `--workers` | 单模型内部记录并发数，默认 1（LLM 调用是 IO 密集型） |
| `--feature-deep` | `pair`（及诊断 `single`）中让特征抽取按类别分工再汇总；默认单次 flat 抽取更省往返；`all_in_one` 传它会直接报错 |
| `--allow-retry` / `--no-allow-retry` | 是否补发结构化输出错误；默认 `pair`/`synonym` 允许，`all_in_one` 禁止；不改变传输层的 `timeout` / `max_retries` 配置 |
| `--max-requests` | 每个 agent 对每条候选的请求预算，默认 8；0 或负表示不限；超预算未发出的调用记为失败并转人工复核 |
| `--batch-max-requests` | 整批所有 agent 共用的请求预算，默认 0 = 不限；达到上限后余下调用不再发出，记录照常落盘并转复核 |
| `--no-llm` | 不调用任何模型，只做本地查表与落盘；不能与多模型投票同用（`--print-prompt` 除外）；不补造语义证据 |
| `--print-prompt` | 离线预览正式图提示语与输入；不读模型密钥、不预热、不建日志或输出；仅正式图支持；不能证明标注已完成 |
| `--batch` | `auto`（默认，能用原生 Batch 就用，否则同步回退）、`native`（必须原生，不可用报错）、`off`（纯同步） |
| `--batch-cache` / `--batch-resume` | 原生 Batch sidecar 路径（默认 `<输出>.batch-cache.jsonl`）；续跑时指向同一份缓存，并继续收缓存旁 `.jobs.json` 里未终结的 batch |
| `--batch-poll-seconds` / `--batch-timeout-seconds` / `--batch-chunk-size` | Batch 轮询间隔默认 30 秒；单 batch 等待上限默认 86400 秒（0 = 不限，超时不会重复提交，可加 `--batch-resume` 继续收）；分片大小默认 5000 条请求 |
| `--sync-cache` / `--sync-resume` | 可选的同步成功节点缓存（默认不写）；续跑必须显式指定原 `--sync-cache`；只保存通过业务校验的成功结果，与原生 `--batch-cache` 分开 |
| `--out-file` / `--out-dir` | 直接指定最终 JSONL，或指定结果目录（默认项目根目录 `results/`，文件名按配置目录生成） |
| `--overwrite` | 允许覆盖同名输出（默认拒绝）；覆盖前清空，不会把历史记录混进新结果 |
| `--no-pairs-csv` | 不导出同名 `.csv` 成对信息 |
| `--list-graphs` | 打印可用图、所需 agent 和默认 limit 后退出 |
| 兼容参数 | `--all-candidates` 不再展开候选，只提示一句；`--no-syntax`、`--batch-inference` 对正式标注不改变输入或执行，仅保留旧命令不报错 |

### 兼容入口

除了 `python -m annotate`（或等价的 `python annotate`），还有两个旧写法继续可用：

```bash
# 旧单次标注入口：转发到 --graph all_in_one --engine all-in-one，默认 limit=1、默认禁止结构化补发
python -m annotate.all_in_one --corpus results/location_pairs.jsonl --corpus-type localization --limit 5 --batch off --out-file results/all_in_one.jsonl

# 旧 engine 写法：all-in-one 等价于 all_in_one；staged 默认 pair
python -m annotate --engine all-in-one --corpus results/location_pairs.jsonl --corpus-type localization --limit 1 --print-prompt
```

`--engine all-in-one` 不能和 `--graph pair` 等相反图组合；`--engine staged` 不能和 `--graph all_in_one` 组合。旧参数 `--all-candidates` 现在一行就是一个合格句对，不再按候选展开；`--no-syntax` / `--batch-inference` 在正式图中只是兼容占位。

## 多模型投票与重试

### 投票怎么算

给 `--models` 两个及以上不同配置名时，各模型对**同一批输入**独立跑完所选图，再逐条加权投票：

- 权重来自模型配置里的 `voting_weight`，缺省为 1，必须是 `>= 1` 的整数；布尔、字符串、0、负数、小数都会被拒绝。可用 `model_config/models.json` 或[配置说明](../config_files/README.md)相关文档核对。
- 采用“唯一最高票”（plurality）：加权得分最高的标签只有一个才采纳为 `accepted`；两个及以上标签并列最高是 `tie`；没有任何有效票是 `no_valid_votes`。后两种统一记为 `discarded`。
- 平票或无有效票的记录：`voting_label=null`，正式图中 `judgement.same_meaning=null`，来源写成 `voting_tie` / `voting_no_valid_votes` 一类，并强制 `admission.is_admitted=false`、`review_required=true`。
- 有模型缺票或弃权，但其余票仍产生唯一最高票时，投票仍可能 `accepted` 并写出 `voting_label`；不过 `voting.incomplete=true`，同时写入 `admission.is_admitted=false`、`review_required=true`（原因码 `voting_incomplete`）。**看到 `voting_label` 别急着用，先看准入与 `voting.incomplete`**。
- 一个模型对同一候选出现重复记录时，该模型在这个候选上按弃权处理，并记入 `duplicate_models`，最终记录转复核。
- 最终记录保留**代表模型**的完整字段（按 `model_order` 取第一个投出获胜标签的模型；平票时只为代表字段取第一个有记录的模型），不会把 A 的特征和 B 的图式拼在一起。保留 `voting` 块：`status`、`winner_label`、`winner_model`、`scores`、`valid_weight`、`configured_weight`、`missing_models`、`invalid_models`、`incomplete`、`ballots`、`duplicate_models`。
- 个别模型失败前已经写出的记录仍参与投票；全部模型都失败才中止。只有 `--models` 一个名字时自动按单模型运行，不投票，也不创建 `.models/` 目录。
- 投票不能与 `--no-llm` 同用（`--print-prompt` 预览除外）；`--models` 里重复写同一个模型名会报错。

### 重试与预算

- **传输重试**沿用模型配置里的 `timeout`、`max_retries` 与退避策略，和本模块的 `--allow-retry` 是两回事。
- **结构化输出补发**：模型返回的结构不合法时，是否再问一次由 `--allow-retry` / `--no-allow-retry` 控制。默认 `pair`、`synonym` 允许，`all_in_one` 禁止；显式开关会覆盖所有相关 agent 的默认。
- **请求预算**：`--max-requests` 限制每个 agent 对每条候选的请求数（默认 8）；`--batch-max-requests` 限制整批共用预算（默认 0 不限）。超预算的调用不再发出，对应记录如实记为失败并转入人工复核，不会伪造一个语义结论。

## 离线预览与 Batch 续跑

### `--print-prompt` 离线预览

`--print-prompt` 只在正式图可用。它会先按正常规则校验配置目录、读取并抽样句对，然后构造离线 agent，打印实际 system prompt、使用的提示词/配置表路径以及可渲染的用户消息：

- `pair`：打印两侧真实的 feature 用户消息；schema / judge 依赖运行时特征、图式与条件示例，只打印 system prompt 并说明下游依赖，不虚构上游输出。
- `synonym` / `all_in_one`：打印真实用户消息。
- 多模型预览只展示共同输入，不读模型配置、密钥或投票权重；不预热、不调用模型、不建日志或输出文件。
- 如果按筛选条件没有可用句对，预览会失败而不是打印一份空内容。预览成功也不代表真实 API 密钥和网络可用。

### 原生 Batch 与同步缓存

- `--batch auto`（默认）在模型配置支持原生 Batch 时走原生；未支持则走同步链路。`--batch native` 要求必须使用原生，不可用直接报错，不静默回退。`--batch off` 全部同步。
- `--batch-cache` 默认落在 `<输出 JSONL>.batch-cache.jsonl`。`--batch-resume` 用来复用同一份缓存，并继续收取缓存旁 `<缓存名>.jobs.json` 里尚未终结的 batch。默认每一轮不加 `--batch-resume` 会重新开始，避免旧结果混进新配置的产物；超时后 batch ID 已落盘，不会重复提交，加 `--batch-resume` 继续收即可。
- `--sync-cache` 是另一套机制：把已通过业务校验的同步成功节点结果存到 sidecar，默认不写；`--sync-resume` 必须显式指定原 `--sync-cache` 路径。模型、提示词、输出 schema、配置表等身份变化时会拒绝复用。
- 原生 Batch 成功结果只归 `--batch-cache` 管理，不会写进同步 sidecar；不要把两种缓存混着当一份用。

## 配置、提示词与代码导航

### 配置与提示词在哪里

- 特征类别、图式表、判定表与对应示例：
  - 方位词：[`config_files/localization/annotate/`](../../config_files/localization/annotate/)
  - 趋向动词：[`config_files/direction/annotate/`](../../config_files/direction/annotate/)
- 提示词模板：`system_prompt/annotate/` 下的 `pair/`、`synonym/`、`all_in_one/` 及共享特征片段（[提示词目录](../../system_prompt/annotate/)，维护说明见[提示词维护索引](../system_prompt/README.md)）。
- 想用浏览器改这些 JSON5 / CSV 配置，见[可视化配置编辑器](../config_editor/README.md)和[配置目录总览](../config_files/README.md)。
- 趋向动词目前默认的特征与图式表仍是空骨架（或尚未补齐到可直接产出完整分类），不能据此认为已有完整分类体系；跑完整标注前请自行补表并先用小样本验证。

### 代码导航（内部实现速查）

| 文件/目录 | 负责什么 |
| --- | --- |
| [`annotate/cli.py`](../../annotate/cli.py)、[`cli_args.py`](../../annotate/cli_args.py)、[`cli_constants.py`](../../annotate/cli_constants.py) | 参数解析、图选择、默认 limit 与轻量 `--help` |
| [`spatial_runner.py`](../../annotate/spatial_runner.py) | 调度、并发、缓存、日志、投票与结果写出 |
| [`spatial_graphs.py`](../../annotate/spatial_graphs.py) | 各图节点连接、序列化、过滤与 `admission` 计算 |
| [`spatial_agents.py`](../../annotate/spatial_agents.py) | 特征、图式、同义、all-in-one 等 agent 与请求预算 |
| [`spatial_tools.py`](../../annotate/spatial_tools.py)、[`annotation_tables.py`](../../annotate/annotation_tables.py) | 输入读取、身份字段、配置/查表与 CSV 列定义 |
| [`limit_sampler.py`](../../annotate/limit_sampler.py)、[`voting.py`](../../annotate/voting.py) | 抽样模式与多模型加权投票 |
| [`prompt_examples.py`](../../annotate/prompt_examples.py)、[`prompt_cache.py`](../../annotate/prompt_cache.py)、[`token_usage.py`](../../annotate/token_usage.py) | 提示示例选择、缓存与 token 统计 |
| [`all_in_one.py`](../../annotate/all_in_one.py) | 旧单次标注兼容入口，转发到统一 runner |
| [`export_pairs_csv.py`](../../annotate/export_pairs_csv.py)、[`sample_pairs_csv.py`](../../annotate/sample_pairs_csv.py)、[`migrate_result_ids.py`](../../annotate/migrate_result_ids.py) | 成对 CSV 导出、抽样和旧结果 ID 迁移 |

## 注意事项与排错

- **正式图不会替你补上游课**：没有合格句对就先回 [`replace`](../replace/README.md)；报“不是替换阶段产出的句子对”说明输入不是 1.0 句对；报 `corpus_type` 不一致说明 `--corpus-type` 与句对来源配置目录不一致。
- **`--limit 0` 是非法值**：正式图会直接报参数错误；如果想先验证配置，用 `--limit 1` 或 `--print-prompt`。不要把它和 `evaluate --limit 0` 混淆（后者表示选 0 条）。
- **`--no-llm` 只适合查表和管道冒烟**：它不会补造语义证据，相关维度常为 `unknown` / `no_llm`，`is_admitted` 通常为 `false`。
- **`: `status=ok` 不等于可用**：请按 `admission.is_admitted`、逐维度取值和 `review_required` 筛选正式数据；CSV 里也有“是否准入”列。
- **默认拒绝覆盖**：同名 JSONL、CSV、summary、多模型原始文件或缓存附属路径冲突时会提前报错；确认后加 `--overwrite`。ID 迁移工具只重编 ID、排序和导出 CSV，**不会升级旧 schema 或补齐缺失证据**。
- **真实运行前检查模型配置与密钥**：本模块不会自动启停本地推理服务；使用本地模型前请确保服务已就绪，配置与密钥准备见[环境与模型配置](../../README.md#快速安装)与[本地模型服务说明](../model_config/LOCAL_MODEL_SERVICE.md)。`--help`、`--list-graphs` 和 `--print-prompt` 都不读取模型密钥、也不验证真实 API 连通性。
- **后续分析**：单模型与投票结果可交给 [annotate 离线分析工具](../analyze_tools/annotate/README.md)导出审查 CSV 或按 `candidate_key` 比较；再交给 [`evaluate`](../evaluate/README.md) 做独立模型评测。历史迁移记录见[阶段迁移说明](../archive/stage-migration.md)。
