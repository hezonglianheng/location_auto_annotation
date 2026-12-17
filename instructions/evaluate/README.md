# evaluate：拿已有标注当参考，考一考待测模型

`evaluate` 是一个**独立评测入口**，不包含在 `pipeline.py` 的 `extract → replace → annotate` 编排里。它读取已有的句对标注与参考答案，让待测模型重新判断“这对话是不是同义”，再统计模型与参考答案的一致率、覆盖率和分类指标。

先记住一句最重要的话：**这里衡量的是“与参考答案的一致性”，不是“真实语言能力”的绝对分数**。参考答案通常来自 `annotate` 的模型标注，不是人工金标准；如果待测模型曾经参与参考标注或投票，分数还可能偏乐观。使用时请把报告里的指标读作“与参考标注的一致率”。

[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [参考标注：annotate](../annotate/README.md) · [evaluate 离线分析工具](../analyze_tools/evaluate/README.md)

## 主要功能

- 读取单模型 `annotate` 结果、多模型投票结果，或由导入器转换的外部原始句对。
- 提供 `--step 0` 到 `4` 共五档评测：直接判断、单次完整标注（禁/启查表）、分步标注（禁/启查表）。
- 一次评测多个模型，每个模型**各自独立写报告**，评测阶段不会重新投票。
- 支持同步并发、原生 Batch、请求去重、可选同步成功节点缓存、Batch 续跑与失败项补跑。
- 报告固定白名单输出、递归脱敏，保留参考标签来源、跳过原因、失败原因和复现信息。

## 实现流程

```text
参考标注 JSONL（或目录直属的 *.jsonl）
  → 校验并提取参考标签、过滤无效项、按身份去重
  → 按 --offset / --limit 选择样本
  → 只把句子与清洗后的关注词交给待测模型（不复制参考答案/特征/图式）
  → 按 --step 执行对应 agent 流程
  → 对照参考答案计分
  → 每个待测模型写独立 JSON 报告 + 逐条 .details.jsonl
```

1. **准备参考样本**：解析两侧句子、参考标签和来源身份。无效 JSON、非对象、缺句对、参考标签无效、平票/未采纳投票、非空间、不通顺、重复记录等都会跳过并计数，不会发给模型。
2. **隔离答案与预测**：模型输入只保留句子文本与清洗后的关注词定位信息；参考 `judgement`、`features`、`schema`、`grounding`、筛选结果都不复制给待测模型。`step 3/4` 的下游只使用**本次**生成的中间结果。
3. **复用标注实现**：五档评测调用 `annotate` 的 agent 和节点，通过评测专用适配器控制是否启用查表，不修改生产标注的全局注册表，也不调用生产 `read_pair` 准备节点。
4. **执行与汇总**：`inference.py` 负责同步、原生 Batch、请求去重、缓存身份检查和脱敏；`runner.py` 负责多模型并行、进度和报告；`metrics.py` 做纯本地计分。

### 五档 `--step` 怎么选

`--step` 默认 `0`，只接受 `0`、`1`、`2`、`3`、`4`。

| `--step` | 模式 / 图 | 实际执行 | 本地图式 / 判定查表 |
| ---: | --- | --- | --- |
| `0`（默认） | `synonym` | 直接判断两句是否同义 | 不使用 |
| `1` | `all_in_one` | 一次响应给出两侧特征、图式与同义关系 | 禁用：采用并校验模型结论 |
| `2` | `all_in_one` | 同一次完整标注 | 启用：保留生产语义，本地表命中可覆盖模型图式 / 判定 |
| `3` | `pair` | 分步 `feature → schema → judge` | 禁用：采用并校验模型结论 |
| `4` | `pair` | 分步 `feature → schema → judge` | 启用：查表优先，未命中再交模型 |

两点容易误会：

- **“禁用查表”不等于“不读配置”**。`step 1/3` 仍使用共享类别定义、按本侧关注词收窄的图式候选及对应示例，也会校验特征和图式名；只是不执行“按特征自动匹配图式”或“按图式对自动判定同义”的查表结论覆盖。配置里的候选/示例与输入记录里的参考图式不是一回事。
- **当前评测复用 `annotate` 提示词**，不读取历史的 `system_prompt/evaluate/` 模板。`--prompt-dir` 已停用，传入会直接参数错误（退出码 2），在 `--print-prompt` 下也一样。

`--corpus-type` 默认 `localization`（方位词，兼容别名 `方位词` / `location` / `loc`）；趋向动词要显式传 `direction`（兼容别名 `趋向动词` / `dir` / `direction_verb`），也可以填 `config_files/` 下自定义目录名。英文别名不区分大小写，**不按文件名推断**，即使文件名含 `direction` 也不会自动切换；未知或缺失目录直接参数错误。

## 输入与参考标签

`--corpus`（也支持别名 `--input`）可以是一个 JSONL 文件，或一个目录（只读取目录直属的 `*.jsonl`，不递归）。可以直接传完整的 `annotate` 输出，不需要事先手动删行；被过滤的记录只做数量统计，不发送给模型。

### 参考标签从哪来

| 输入形态 | 识别方式 | 如何取参考答案 |
| --- | --- | --- |
| 单模型 `annotate` 输出 | 没有 `voting` / `voting_label`，且不是 `model_name="voting"` | 先排除非空间、不通顺、`feature_error*`、`discarded` 等；`judgement.same_meaning` 必须是真正的布尔值 `true` / `false`，字符串 `"true"`、整数 `1` 都不接受 |
| 多模型投票输出 | `model_name="voting"`，或带 `voting` / `voting_label` | 仅当 `voting.status="accepted"` 时读取顶层 `voting_label` 的 `same` / `different`；不会回退到代表模型残留的 `judgement` |
| 投票平票 / 无有效票 | `voting.status="tie"` / `"no_valid_votes"`，或 `status="discarded"` | 跳过并计数（即使代表记录里残留 `judgement`） |
| 投票未采纳 / 状态缺失或无效 | 其他非 `accepted` 状态 | 跳过，不回退到单模型 `judgement` |
| 非空间 / 不通顺 / 不可用记录 | `reality.is_spatial_scene=false`、`semantic.a/b.is_fluent=false`、`status` 为 `feature_error*` / `discarded` 等 | 跳过并单独计数；投票记录若同一行既有 `same` / `different` 又有闸门否定，按 `reference_conflict` 跳过 |
| 投票非二分类标签 | `not_spatial`、`not_fluent*`、`schema:*`、`fluent:*` 等 | 跳过，不会硬算成 `different` |
| 外部原始句对 | `context1` / `context2` / 布尔 `judge` | 先用 `python -m evaluate.import_sentence_pairs` 转成评测格式 |
| 坏行 / 缺句对 / 重复记录 | JSON 解析失败、记录非对象、两侧句子为空、身份键重复 | 跳过并单独计数 |

`accepted` 投票即使带 `voting.incomplete=true`，只要顶层 `voting_label` 是合法的 `same` / `different`，仍可作为参考样本；这符合“最终二分类标签仍存在”的口径。

### 句子与关注词怎么读

- 两侧句子优先取顶层 `raw_sentence` / `replacement_raw_sentence`，以及 `pair.a/b` 里可能的 raw 字段；再回退 `pair.a.sentence` / `pair.b.sentence`，最后兼容 `sentence_a/b`。两侧都要求是非空字符串。
- 关注词来自顶层 `focus_word` / `focus_word_b`，允许缺失；模型初始输入只保留清洗后的关注词信息（词、可用的下标/类型等），不会把参考特征、参考图式、参考判断或筛选结论喂回模型。
- 重复记录按“输入文件 + 记录 `id`”去重；没有 `id` 时按 `(line_no, candidate.index, focus_index, replacement)` 身份去重，避免同一语料被重复计权。
- 评测不重新提取、替换或筛选；`step 1/2` 的评测消息也只会说明“本次只标注，不重复筛选”，不会伪造“两侧检查已通过”的生产状态。

### 参考标签的偏差提醒

- **参考答案不是人工金标准**：使用 `annotate` 结果时，它本身就是模型或规则表的标注；报告里称“与参考标注的一致率”，不要把 `accuracy` 直接说成真实语言能力。
- **参与过参考标注/投票的模型要打折看**：待测模型如果曾用于生成参考标注或参与参考投票，结果可能偏乐观，解读时应明确保留这一点。报告会记录 `reference.policy`、`reference.sources` 和 `reference.models`，可据此复查。
- **外部导入的 `judge`** 也可能是模型或人工混合来源；导入器会保留 `reason` 和原始元信息供审计，但模型评测时不会看到参考答案，只用于计分与明细展示。

## 使用示例

先完成[环境与模型配置](../../README.md#快速安装)。以下命令都在**仓库根目录、已激活的虚拟环境**中执行；`my-model`、`model-a` 等是 `model_config/models.json` 里的模型键，参考文件需由上游 `annotate` 生成或经导入器准备，`results/evaluate/` 是运行时输出。真实评测会调用模型并可能产生费用。

```bash
# 直接同义判断（step 0 默认），全部有效样本
python -m evaluate --corpus results/location_annotated.jsonl --corpus-type localization --models my-model --step 0 --batch off

# 只评测前 100 个有效样本（--limit 0 则是一条都不选）
python -m evaluate --corpus results/location_annotated.jsonl --corpus-type localization --models my-model --step 0 --limit 100 --batch off

# 趋向动词显式指定配置目录；多个模型分别评测、各自写报告
python -m evaluate --step 3 --corpus results/direction_annotated.jsonl --corpus-type direction --models model-a model-b --workers 8 --model-workers 0 --batch off

# 五档任选其一；例如分步查表评测 step 4
python -m evaluate --step 4 --corpus results/location_annotated.jsonl --corpus-type localization --models my-model --batch off

# 离线查看提示词，可省略 --models，不读模型配置、不调模型、不写文件
python -m evaluate --step 4 --corpus results/location_annotated.jsonl --corpus-type localization --print-prompt

# 查看完整参数
python -m evaluate --help
```

`--step` 省略就是 `0`。`--offset` / `--limit` 按筛选后的**可评测有效记录**计数，不是原始物理行数；筛选、offset、limit 之后没有样本时会写 `run_status="no_samples"` 的报告（不请求模型，指标比率为 `null`），退出码仍为 0。

### 导入外部句对

`config_files/sample_sentence_pairs.json` 是仓库自带的原始句对格式样例（JSON 数组，字段包括 `context1`、`context2`、`judge` 等）。它**不是** `evaluate` 的评测输入，直接传给 `--corpus` 不会得到可评测样本；先经过导入器转换：

```bash
# 用仓库自带样例导入
python -m evaluate.import_sentence_pairs config_files/sample_sentence_pairs.json --output results/evaluate/sample_sentence_pairs.jsonl

# 用自己的原始句对文件（JSON 数组或 JSONL）导入
python -m evaluate.import_sentence_pairs data/reference_pairs.json --output results/evaluate/imported.jsonl

# 用导入后的文件评测
python -m evaluate --corpus results/evaluate/imported.jsonl --corpus-type localization --models my-model --step 0 --batch off
```

导入器做了什么：

- 输入必须是 JSON 数组或 JSONL；每行/每项必须是 JSON 对象。
- `context1` / `context2` 必须是非空字符串；`judge` 必须是严格的布尔值 `true` / `false`，字符串或数字都会被拒绝。
- 输出每条包含 `id`、`pair.a/b.sentence`、`judgement.same_meaning`（由 `judge` 映射而来）、`judgement.reason`（原 `reason` 若存在，仅供审计），以及保留来源字段的 `reference_meta`（`source` / `qid` / `oid` / `context1_hint` / `context2_hint` / `template` / `subjects` / `event` / `difference`）。
- `id` 用 `source-qid-oid-序号` 生成，即使原始 `qid` 重复也不会被评测入口当成重复记录丢掉。
- 输出文件使用原子写出；输入与输出指向同一文件（含硬链接/符号链接）无论是否 `--overwrite` 都会拒绝；输出已存在默认拒绝，需显式 `--overwrite`。

导入器参数：

| 参数 | 说明 |
| --- | --- |
| `input` | 原始句对文件：JSON 数组或 JSONL |
| `--output` / `-o` | 输出的评测用 JSONL 路径，必填 |
| `--overwrite` | 允许覆盖已存在的输出文件（默认拒绝；输入输出同文件仍被禁止） |

### 评测参数表

| 参数 | 用途与默认值 |
| --- | --- |
| `--corpus` / `--input` | 参考标注 JSONL 文件或目录，必填；目录只读直属 `*.jsonl` |
| `--models` / `--model` | 一个或多个待测模型配置键；多个模型分别评测、各自写报告，不在评测阶段投票；除 `--print-prompt` 外必填 |
| `--step` | 评测档位 `0`–`4`，默认 `0`；含义见上表 |
| `--corpus-type` | 配置目录名或旧别名，默认 `localization`；不按文件名推断 |
| `--limit` / `--offset` | 只评测筛选后有效记录的前多少条、跳过前多少条；**默认全量**，`--limit 0` 表示选 0 条（与 `annotate` 正式图禁传 0 不同），`--offset` 默认 0 |
| `--workers` | 单个模型内部并发数，默认 8 |
| `--model-workers` | 同时评测几个模型，默认 0 = 有几个并行几个；每个模型内部仍按 `--workers` 并发，总线程数约为两者乘积 |
| `--out-dir` | 报告输出目录，默认项目根目录 `results/evaluate/` |
| `--overwrite` | 允许覆盖同名已有报告（默认拒绝）；不绕过续跑身份校验 |
| `--details` / `--no-details` | 是否另写同名 `.details.jsonl` 逐条预测，默认写 |
| `--progress` / `--no-progress` | 是否显示每个模型的推理进度，默认显示；不影响报告、明细和诊断日志 |
| `--print-prompt` | 离线打印本 step 的 agent 提示语、配置路径和可渲染消息；可省略 `--models`；不读模型配置/密钥、不调模型、不写文件；没有可评测样本会报错 |
| `--batch` | `auto`（默认，受理前原生入口不可用则同步回退）、`native`（必须原生，不可用报错）、`off`（纯同步） |
| `--batch-cache` | 原生 Batch 结果 sidecar 路径，默认 `<报告文件>.batch-cache.jsonl`；`--batch-resume` 时必须显式指定旧缓存路径 |
| `--batch-resume` | 复用显式 `--batch-cache` 里的旧结果，并继续收 `.jobs.json` 里未终结的 batch；生成带新时间戳的报告 |
| `--batch-poll-seconds` / `--batch-timeout-seconds` / `--batch-chunk-size` | 轮询间隔默认 30 秒；单 batch 等待上限默认 86400 秒（0 = 不限）；一个原生 batch 最多 5000 条请求 |
| `--sync-cache` | 可选的同步成功节点结果 sidecar；默认不写；与 `--batch-cache` 分开，只保存通过业务校验的成功结果 |
| `--sync-resume` | 复用 `--sync-cache` 的旧成功结果并继续本轮；必须显式指定旧 `--sync-cache` 路径 |
| `--prompt-dir` | 已停用；传入直接报参数错误（退出码 2），没有新目录替代含义 |

## 输出文件与报告

默认写入项目根目录 `results/evaluate/`（可用 `--out-dir` 改）。设模型配置名经安全清洗后的文件名为 `M`，档位为 `N`，同一次运行共用的 UTC 秒级时间戳为 `T`（格式 `YYYYMMDDTHHMMSSZ`）：

```text
<M>_step<N>_<T>.json                 汇总报告（schema_version = 3）
<M>_step<N>_<T>.details.jsonl        逐条预测（默认写，--no-details 关闭）
<M>_step<N>_<T>.json.batch-cache.jsonl   原生 Batch 默认缓存路径（--batch off 不使用）
```

例如 `deepseek-flash_step3_20261115T010203Z.json` 及对应的 `.details.jsonl`。时间戳是 UTC，可能和本地日期不同；同模型同 step 同秒的同名报告默认拒绝覆盖，确认后可加 `--overwrite`。如果两个模型配置名清洗后变成同一个文件名，会直接报错，请改用可区分的配置键。多模型评测共享同一个运行时间戳，但每个模型各写各的报告与明细。

### 汇总报告里有什么

报告只输出固定白名单，**不复制原始 `cfg`、`request_policy`、`batch.extra` 等任意扩展配置**；端点、错误、日志、嵌套诊断等会递归脱敏。主要块：

- 路由与状态：`schema_version`（3）、`step`、`mode`、`allow_lookup`、`corpus_type`、`run_status`。
  - `run_status` 取值：`ok`、`partial`、`failed`、`error`、`no_samples`。模型完全没跑起来时 `metrics` 为 `null`，不会伪造全错分数。
- `model`：白名单模型信息，如 `config_key`、`provider`、`model_name`、脱敏 `endpoint`、`temperature`、`proxy_mode`、`request`（超时/重试等）、`batch`（是否启用、协议、脱敏原因等）。
- `input`：输入文件路径、SHA-256、字节数；`pipeline`：路由信息和 `materials`（提示词/配置表/示例/输出 schema 路径与哈希等）；`reproducibility`：实际执行模式、调用、生成参数与配置指纹。
- `selection`：`offset`、`limit`、`eligible`、`selected`、`unselected`；`counts`：`records_read`、`eligible`、`selected`、`evaluated`、`failed`、`unique_requests`、`skipped`、`duplicates`；`skipped_by_reason`：按原因统计的跳过数量。
- `reference`：参考标签策略、参考来源计数、参考模型计数。
- `metrics`：见下节指标；`failures_by_reason`：预测失败原因计数；`agent_stats`、`prediction_sources`：实际请求/缓存/重试统计与预测来源（注意 `prediction_sources.source` 不是参考标签来源）。
- `batch` / `batch_error`、`sync_cache` / `sync_retries`、`outputs`（报告、明细、缓存路径）、`run`（起止时间与耗时）、`evaluation_note`、`error`。

### 逐条明细 `.details.jsonl`

每行一条选中样本的记录，包含：`step` / `mode` / `allow_lookup` / `corpus_type`、`input_file`、`input_line_no`、`id`、`line_no`、`candidate`、`sentence_a/b`、`focus_word` / `focus_word_b`、`reference`、`reference_source`、`reference_model`、`annotation_status`、`voting_status`、`prediction`（`same` / `different` / `null`）、`same_meaning`（布尔或 `null`）、`source`、`features`、`schema`、`history`、`correct`（布尔或 `null`）、`status`（有有效预测时为 `ok`，否则为 `error`）、`reason`、`error`、`error_kind`。失败时的中间结果也会保留；`step 0` 的 `features` / `schema` 为 `{}`。

> 注意：明细文件本身不记录待测模型名（汇总报告的 `model.config_key` 里有），离线脚本通常靠文件名辨认模型；改文件名时请保留模型标识。

### 如何阅读指标

| 指标 | 含义 |
| --- | --- |
| `accuracy` | 主一致率：答对数量 / 全部选中样本；**预测失败也计入分母并按未答对处理** |
| `accuracy_on_success` | 只在成功返回有效预测的样本中计算的一致率 |
| `coverage` | 成功给出有效预测的样本比例 |
| `confusion` | 混淆矩阵，行是参考标签、列是模型预测，标签顺序固定 `same` / `different` |
| `failed_by_reference` | 按参考标签统计的失败样本数 |
| `per_label` | 每个类别的 `support`、`predicted`、`true_positive`、`false_positive`、`false_negative`、`precision`、`recall`、`f1` |
| `macro_f1` / `weighted_f1` | 两个类别的宏平均 / 按 support 加权的 F1 |
| `total`、`success`、`failed`、`correct` | 样本总数、成功预测数、失败数、答对数 |

**不要只看 `accuracy_on_success` 忽略 `coverage`**。失败样本会进入对应参考类别的 support 和 false negative；零分母的 P/R/F1 记 `0.0`，没有任何样本时各比率为 `null`。如果模型大量失败，主 `accuracy` 会体现出来，而不是让指标“越失败越高”。

### 进度显示与退出码

- 每个模型显示一条进度；分母是**去重后的逻辑请求数**（与报告 `unique_requests` 同口径），不是选中样本数。多个样本可能共用同一个请求；100% 表示每个请求都拿到预测或明确错误，不表示全部答对，也不表示报告已写完。
- 终端（TTY）显示动态进度条；重定向到文件或管道时改为 0%/25%/50%/75%/100% 里程碑整行输出，不写 `\r` 或 ANSI 控制符。`--no-progress` 只关闭进度显示，不影响诊断日志、报告、明细或缓存。
- 正常运行、无样本（`no_samples`）、提示词预览返回 `0`；部分失败（`partial`）、全部失败（`failed`）、模型运行错误或报告写出失败返回 `1`；参数错误返回 `2`。既有路径等预检错误仍可能直接抛出异常作为非零退出。

## Batch、缓存续跑与失败补跑

### 原生 Batch 与同步缓存

- `--batch auto`：有可用原生 Batch 配置时走原生；只在**受理前**明确不可用时回退同步，不确定是否受理的超时不回退。`--batch native` 不可用直接报错，不静默回退；`--batch off` 完全走同步。
- 原生 Batch **一旦受理**（包括恢复的旧 job），失败、缺失、超时项只记错误，**不会在评测层偷偷改走同步重发**，避免改变评测口径或重复计费。已完成的部分结果会保留；已受理的失败项即使续跑也不会重新提交。需要补跑时走下面的 `evaluate.rerun`。
- `--batch-resume` 必须同时显式指定旧 `--batch-cache`，因为新报告默认文件名带新时间戳；续跑会生成新时间戳报告，可换 `--out-dir`，但缓存身份仍绑定原来的绝对路径。
- 缓存组包括逐请求缓存 `C`、`C.jobs.json`（原生 job 与请求键）、`C.meta.json`（公开模型摘要与不可逆配置签名）、`C.evaluate.json`（评测身份与原生提交生命周期）和 `C.lock`（操作系统独占锁，锁文件保留属正常）。同一缓存同时只允许一个评测进程使用。
- 恢复前会校验评测身份、提交生命周期、共享模型身份及 job 记录；step / 语料类型 / 模型 / 提示词 / 配置表 / 示例 / 输出 schema / 策略 / 实现哈希或不可见配置摘要变化、缓存被复制到别处、旧版身份（schema 1/2）等都会**拒绝续跑**，不会先清洗或改写缓存文件。没有 `--batch-resume` 是显式新一轮，会重置所用缓存；`--overwrite` 只控制同名报告/明细，不绕过续跑身份校验。不要靠删身份文件或去掉 resume 来“修复”未核对的付费任务。
- 如果提交超时且没有可恢复 job ID，缓存可能标记 `resume_blocked` / 不确定受理；应先在供应商控制台核对受理、计费和结果，再决定是否另开新缓存，不要手工删安全标记强行重发。
- `--sync-cache` 是**同步成功节点**的 sidecar，默认不写；只保存通过业务校验的成功结果，失败、空结果和未完成请求不写入。配合 `--sync-resume` 可在中断后只补缺失节点，且必须显式指向旧 `--sync-cache`。原生 Batch 成功结果只写 `--batch-cache`，不会写进同步 sidecar；需要同步续跑时应使用 `--batch off` 并另行指定同步缓存。两种缓存可以分开使用，不要混为一份。
- 多模型显式共享 `--batch-cache` 基路径时，会按模型安全名拆成各自缓存路径，避免模型之间互相覆盖；逐模型续跑时请传对应旧路径或保持原基路径与相同模型列表。

### 补跑失败项：`evaluate.rerun`

评测明细里可能有调用超时、网络失败、结构化输出失败等 `status=error` 或 `prediction=null` 的条目。补跑工具只挑这些失败候选重新请求，**不修改原明细**，另写一份回填后的明细和包含“补跑前 / 补跑 / 合计”三套统计的新报告：

```bash
# 指定明细与模型，并临时调大 SDK 超时
python -m evaluate.rerun --details results/evaluate/my-model_step0_20261123T010203Z.details.jsonl --model my-model --timeout-seconds 240

# 省略 --model 时，从同名汇总报告读取 model.config_key
python -m evaluate.rerun --details results/evaluate/my-model_step0_20261123T010203Z.details.jsonl

# 补跑结果写到另一个目录并允许覆盖同名补跑输出
python -m evaluate.rerun --details results/evaluate/my-model_step0_20261123T010203Z.details.jsonl --out-dir results/evaluate/rerun --overwrite
```

补跑规则：

- `--details` 必须是单个 `.details.jsonl` 文件；输入原明细、同名原报告及原报告指向的旧 Batch 缓存都按只读输入保护，即使加 `--overwrite` 也不会覆盖它们。
- 只重跑 `status=error` 或 `prediction=null` 的行；原成功行保持原样。坏 JSON、缺参考标签、坏句对、路由非法等无法安全补跑的行会被跳过并统计，不会伪造结果。
- 整份明细必须只有一个一致的路由（`step`、`corpus_type`、`mode`、`allow_lookup`）；混入多个路由会报错。`--model` 与同名报告里的 `model.config_key` 不一致也会报错；若既没给 `--model` 又找不到同名汇总报告，会提示模型无法确定。
- 默认输出目录与输入明细同目录。输出文件以原明细前缀命名：
  - `<原明细前缀>_rerun_<UTC时间>.json`：补跑汇总，`schema_version=1`、`kind="evaluate_rerun"`，含 `input`、`route`、`model`、`run`、`original`（补跑前指标与不可评分计数）、`rerun`（候选/尝试/成功/失败/跳过/未开始/未知、错误类型及补跑指标）、`total`（合并后指标、不可评分与变化计数）、`batch`、`outputs`、`evaluation_note`。
  - `<原明细前缀>_rerun_<UTC时间>.details.jsonl`：按原行序排列的逐条明细，补跑结果已回填；失败和跳过状态保留在对应行。
- `--timeout-seconds` 与 `--max-retries` 只作用于本次补跑，不修改 `model_config/models.json`；原配置超时的失败建议优先尝试 180–300 秒。默认并发 8，默认 `--batch off`（补跑通常量小，同步最直接）。若改用原生 Batch，`--batch-cache` 必须是尚不存在的新缓存；补跑不复用旧缓存，指向已有缓存会报错。
- 退出码：正常、`no_candidates`、`skipped` 返回 `0`；`error` / `failed` / `partial` 返回 `1`；输入、路径或配置类 `ValueError` / `OSError` 返回 `2`。如果补跑中 Batch 已受理但结果不完整，报告里的 `run.requests_may_have_been_sent` 与 `batch` 摘要会提示再次补跑前先核对供应商侧受理和计费，避免重复提交。

补跑参数表：

| 参数 | 说明 |
| --- | --- |
| `--details` | 原评测写出的 `.details.jsonl`（单文件），必填 |
| `--model` | 待测模型配置名；省略时读取同名汇总报告的 `model.config_key` |
| `--out-dir` | 补跑输出目录，默认与输入明细同目录 |
| `--overwrite` | 允许覆盖同名补跑输出，默认拒绝；输入明细本身永远不会被覆盖 |
| `--workers` | 补跑并发数，默认 8 |
| `--timeout-seconds` | 本次请求的 SDK 超时秒数，正数；默认沿用模型配置 |
| `--max-retries` | 首次请求之外最多再试几次，非负整数；默认沿用模型配置，仅影响本次补跑 |
| `--batch` | `off`（默认）/ `auto` / `native` |
| `--batch-cache` | 本次原生 Batch sidecar 路径；若使用，必须是不存在的新缓存 |
| `--batch-poll-seconds` / `--batch-timeout-seconds` / `--batch-chunk-size` | 原生 Batch 轮询、等待上限（0 = 不限）、分片大小，默认 30 / 86400 / 5000 |
| `--progress` / `--no-progress` | 是否显示补跑进度，默认显示 |

## 配置、提示词与代码导航

### 共用资源在哪里

五档评测复用 `annotate` 的提示语、输出 schema、配置和示例，而不是旧 evaluate 模板：

- 提示词：`system_prompt/annotate/synonym/annotate_synonym_judgement.txt`（step 0）、`system_prompt/annotate/all_in_one/annotate_all_in_one.txt`（step 1/2）、`system_prompt/annotate/pair/` 下的 feature / schema / judgement 模板及共享特征片段（step 3/4）。目录见 [system_prompt/annotate/](../../system_prompt/annotate/)，维护规范见[提示词维护索引](../system_prompt/README.md)。
- 配置表与示例：
  - 方位词：[`config_files/localization/annotate/`](../../config_files/localization/annotate/)（`feature_classes.json5`、`schema_table.json5`、`judge_table.csv` 及各步骤 `*_examples.json5`）
  - 趋向动词：[`config_files/direction/annotate/`](../../config_files/direction/annotate/)
- 原始句对导入样例：[`config_files/sample_sentence_pairs.json`](../../config_files/sample_sentence_pairs.json)。
- 配置目录说明与浏览器编辑器见[配置目录总览](../config_files/README.md)、[可视化配置编辑器](../config_editor/README.md)。
- 历史 `system_prompt/evaluate/` 模板不再生效；改动它不会影响评测。

### 代码导航（内部实现速查）

| 文件 | 负责什么 |
| --- | --- |
| [`evaluate/runner.py`](../../evaluate/runner.py) | CLI、路径预检、样本选择、模型调度、报告与明细写出 |
| [`evaluate/data.py`](../../evaluate/data.py) | 参考标签提取、句对解析、去重和跳过原因 |
| [`evaluate/annotation.py`](../../evaluate/annotation.py) | 五档评测适配器、干净输入与阶段结果校验 |
| [`evaluate/inference.py`](../../evaluate/inference.py) | 同步/原生 Batch 执行、请求去重、缓存身份、脱敏与公共信息 |
| [`evaluate/metrics.py`](../../evaluate/metrics.py) | 一致率、覆盖率、混淆矩阵与分类指标 |
| [`evaluate/progress.py`](../../evaluate/progress.py) | 多模型运行进度显示 |
| [`evaluate/import_sentence_pairs.py`](../../evaluate/import_sentence_pairs.py) | 外部原始句对格式转换与输出保护 |
| [`evaluate/rerun.py`](../../evaluate/rerun.py) | 失败项补跑、合并明细与补跑/合计统计 |

## 注意事项与排错

- **它不是流水线阶段**：`pipeline.py` 只编排 `extract → replace → annotate`；评测请单独运行 `python -m evaluate`，参考文件准备见 [`annotate`](../annotate/README.md)。
- **`--limit 0` 与 `annotate` 不同**：`evaluate --limit 0` 合法，含义是选 0 条，会得到 `no_samples` 报告；`annotate` 正式图禁传 0。
- **默认是全量**：`evaluate` 省略 `--limit` 会评测所有筛选后的有效记录，第一次试跑建议显式加 `--limit 100` 控制费用与耗时。
- **直接传原始样例不会自动转换**：`config_files/sample_sentence_pairs.json` 请先过 `evaluate.import_sentence_pairs`；`evaluate` 只扫描 JSONL 的参考记录格式。
- **原生 Batch 受理后失败不偷换同步重发**：失败/缺失项留给 `evaluate.rerun` 或明确的续跑流程处理；Batch 续跑必须同时给 `--batch-resume` 和旧 `--batch-cache`，同步续跑必须显式给旧 `--sync-cache`。
- **不自动启停本地推理服务**：在 `evaluate` 中使用本地模型前请自行确保服务就绪；配置和密钥准备见[环境与模型配置](../../README.md#快速安装)与[本地模型服务说明](../model_config/LOCAL_MODEL_SERVICE.md)。
- **help 与预览不等于 API 可用**：`--help` 和 `--print-prompt` 不读取模型配置或密钥、不调用模型；正式评测前请确认模型键有效、网络可达、预算可控。
- **输出与隐私**：报告和明细会递归脱敏，端点与未知扩展配置不会原样泄露；但明细包含原句、关注词和预测内容，请按研究数据管理要求保存。更多离线分析（审查 CSV、指标汇总、多份明细对比、标注与评测对账）见 [evaluate 离线分析工具](../analyze_tools/evaluate/README.md)，历史迁移记录见[阶段迁移说明](../archive/stage-migration.md)。
