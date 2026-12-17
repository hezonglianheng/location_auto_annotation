# extract：从原始文章中提取候选句

`extract` 像一道逐层收窄的“语言现象漏斗”：从原始文章里切出长度合适的句子，用本地句法规则锁定目标词位置，用词网核对空间角色语义，再请大语言模型（LLM）判断“这个位置值不值得收”。输出的 v3 标注记录既保留原句和空白，也保留每个候选的完整判定证据，供下一步 `replace` 机械替换、`annotate` 标注和离线工具复查。

内置配置为方位词 `localization` 与趋向动词 `direction`，也可在 `config_files/<目录名>/` 新建英文、日文等自定义配置。旧 LTP 提取链路与 `*_expressions.json5` 表达式规则已移除；涉及旧流程迁移请见[阶段迁移说明](../archive/stage-migration.md)。

[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [下一步：replace](../replace/README.md) · [extract 离线分析工具](../analyze_tools/extract/README.md)

## 主要功能

- **切句与初筛**：按标点和空白切句，过滤不符合长度要求的片段，并在有限窗口内做跨文件句子去重。
- **句法定位**：读取配置目录自己的 `extract/vocab.json5` 和 Stanza / spaCy 分析结果，用 `dependency_rules.json5` 匹配语言学规则，定位句中的目标词与字符 span。
- **空间角色与词网**：整理“目标物、参照物、动词”等空间角色，并用 Open Multilingual Wordnet 检查角色中心词语义。
- **LLM 逐词筛选**：一笔请求可以塞进多个“句子＋目标词”判定项并并发执行；检查句法语义是否合理、是否表达有效空间义且自洽。
- **证据落盘**：保存候选句、逐词判定、拒绝明细与提取统计，支持后续迁移、补筛和按词抽样。

## 实现流程

```text
原始文章 JSONL
  → 预分块、切句、长度过滤（保留原文空白）
  → 词表初筛、窗口内去重
  → Stanza / spaCy 分词、词性与依存分析
  → dependency_rules.json5 规则匹配
  → 空间角色整理、词网语义检查
  → LLM 逐词筛选
  → v3 原句 JSONL + 提取日志 / 拒绝明细
```

1. **先用低成本条件缩小范围**：读取文章的 `content` 字段，按句末标点切分，默认保留 10–1000 字符的片段；预分块与后端分句保留原文首尾和句内空白，供替换与评测逐字符保真。初筛词表来自当前配置的 `extract/vocab.json5`（可用 `-v` 覆盖）；去重只记住有限窗口内的原句哈希，不保证全语料去重。
2. **再用句法规则定位**：Stanza / spaCy 提供分词、词性、lemma 与依存结果。规则读取同目录 `vocab.json5` 的 anchors，组合词汇、词性与依存条件，并保留候选 token 下标与字符 span。
3. **整理空间角色**：方位词默认检查目标物和参照物；趋向动词默认只检查目标物，动词、参照物仍会记录。角色中心词的 lemma 查询词网。默认跳过 `PROPN`、`PRON`；查不到义项时标为“疑惑”并放行。如何选择英文根词、调整各角色检查范围和复查判定路径，见 [`role_lexeme.json5` 编写指南](../config_files/role_lexeme.md)。
4. **最后调用模型**：一次请求可包含多个判定项，多个请求可并发执行；这种组批**不是**供应商的原生 Batch API。默认开启 LLM 筛选，但只有 `system_prompt/extract/judgement_criteria.txt` 与 `config_files/<类型>/extractable.txt` 都有非空正文时才真正调模型；任一提示语为空时自动跳过，记录按无 LLM 结果输出。筛选器启用只取决于显式配置目录、提示语和非空正文；缺少旧表达式或旧词表不会静默跳过，目标位置直接来自 v3 候选。

为减少重复计算，句法结果按句缓存并批量预填充；v3 主文件按候选落盘，后续替换、标注直接消费 `candidates[]` 及其原文 span。

## 输入与输出

**输入**：单个 JSONL 文件，或目录直属的 `*.jsonl` 文件（`src_path` 传目录时只读取该目录下的 `*.jsonl`）。每行是一篇文章，例如：

```json
{"content": "小猫正安静地趴在桌子下面，桌子上放着一本书。"}
```

**输出**：每行一个原句，结构版本为 `schema_version="3.0"`。主要字段如下。

| 字段 | 含义 |
| --- | --- |
| `version`、`schema_version`、`kind` | 写出程序版本、语料结构版本、`direction` / `localization` |
| `sentence`、`tokens` | 保留空白的原始句子，与分词后的非空白 token 列表 |
| `sources` | `source_file`（绝对路径）、`source_line_no`、`source_document_no`、`sentence_span` |
| `candidates[]` | 本句发现的每个目标词位置；`index` 是候选序号（1 起），`token_index` 是分词下标，`span` 是原文字符区间 |
| `candidates[].role_extract` | `status`、实际句法后端 `tools`、`roles`（figure / ground / event）、命中的 `rule` |
| `candidates[].lexeme_check` | 词网检查三态 `status` 与逐角色 `records` |
| `candidates[].screening` | `status`、`grammar_semantic`（句法语义是否合理）及 `grammar_semantic_reason`、`extractable`（空间义与空间自洽）及 `extractable_reason` |
| `candidates[].attempts` | 规则/变体回退过程，保留每次结构解与检查结果 |

### 候选状态与下游准入

`screening.status` 取值：

| 状态 | 含义 |
| --- | --- |
| `pass` | 模型判定通过：`grammar_semantic` 与 `extractable` 均为真 |
| `fail` | 模型判定不通过：任一维度明确为假 |
| `skip` | 前序步骤（`role_extract` 或 `lexeme_check`）未通过，或该候选按迁移/错误规则被挡住，未进入筛选 |
| `no_llm` | 未调用 LLM 或缺失可用判定（例如 `--no-llm-screen`、提示语为空） |
| `limit` | 受预算/限额限制未完成判定 |
| `error` | 调用或响应解析出错 |

**保存下来不等于筛选合格**。只有 `role_extract.status == "pass"`、`lexeme_check.status == "pass"`，且 `screening.status` 为 `pass` 或 `no_llm` 的候选才进入抽样、替换与标注；`skip` 表示前序步骤未通过。`pass` 候选带有完整模型证据；`no_llm` 候选表示“本地阶段通过但尚缺模型判定”，会在下游 `replace` 启用模型时被补筛。同一句里一个位置出错不会阻塞其他已通过位置。

提取结束后另在项目根目录的 `log/` 中写入统计日志；拒绝明细写入主文件旁的 `<主文件名>.rejected.jsonl`（如 `location_corpus.rejected.jsonl`，记录超长块、句长过滤、零锚点及锚点级失败），同名 `<主文件名>.extract-manifest.json` 的 `candidate_counts` 按筛选状态汇总主文件候选与各产物哈希。**拒绝事件不能与主文件候选相加**。

### 输出文件命名

输出目录 `-t/--tgt_path` 默认为当前目录，**必须已存在**，`extract` 不会自动创建；输出路径存在同名文件时独立入口会直接重写，不像 `replace`、`annotate` 那样要求 `--overwrite`。

| 场景 | 文件名规则 |
| --- | --- |
| 单套内置配置（`localization` / `direction`）且省略 `-o` | `filtered_sentences.jsonl` |
| 单套自定义配置目录且省略 `-o` | `filtered_sentences_<配置目录名>.jsonl` |
| 多套规则且省略 `-o` | 每套规则各写 `filtered_sentences_<配置目录名>.jsonl` |
| 单套规则指定 `-o name` | `name.jsonl`（自动补 `.jsonl`） |
| 多套规则指定 `-o name` | `name_<配置目录名>.jsonl`，`-o` 作前缀 |

多套规则的输出文件名若冲突会直接拒绝混写；请用 `-o` 指定前缀或拆成两次运行。

## 使用示例

先完成[环境与模型配置](../../README.md#快速安装)。以下命令均在**仓库根目录、已激活的虚拟环境**中执行；`my-model` 是本地密钥配置中的模型键（省略 `--screen-model` 时默认 `deepseek-flash`），`data/raw.jsonl` 是自备输入，`results/` 是本地输出目录。

```bash
# 独立入口要求输出目录已存在
python -c "from pathlib import Path; Path('results').mkdir(exist_ok=True)"

# 提取方位词句子，并调用模型筛选
python -m extract data/raw.jsonl -f config_files/localization/extract/dependency_rules.json5 -t results -o location_corpus --screen-model my-model

# 提取趋向动词句子，暂不调用 LLM（仍执行句法分析与词网语义检查）
python -m extract data/raw.jsonl -f config_files/direction/extract/dependency_rules.json5 -t results -o direction_corpus --no-llm-screen

# 省略 -f，按配置目录名自动定位规则（默认 localization）
python -m extract data/raw.jsonl --corpus-type direction -t results -o direction_corpus

# 同时跑方位词与趋向动词两套规则，-o 作为文件名前缀
python -m extract data/raw.jsonl -f config_files/localization/extract/dependency_rules.json5 -f config_files/direction/extract/dependency_rules.json5 -t results -o multi

# 查看完整参数
python -m extract --help
```

### 常用参数

| 参数 | 用途与默认值 |
| --- | --- |
| `src_path` | 输入文件或目录路径；传目录时读取其中的 `*.jsonl` |
| `--corpus-type` | 配置目录名或历史别名（`localization` / `方位词`、`direction` / `趋向动词`，或 `config_files` 下自定义目录名）。省略 `-f` 时按它定位 `config_files/<目录>/extract/dependency_rules.json5`；与 `-f` 都省略时默认 `localization`；与 `-f` 同时给出时必须是单套规则且目录一致 |
| `-f` / `--filter_config_path` | 筛选规则路径（`dependency_rules.json5`），可重复传入或用逗号分隔以同时运行多套规则；旧 `*_expressions.json5` 与 `--nlp-backend ltp` 已移除 |
| `-v` / `--vocab_config_path` | 覆盖初筛词表，可重复或逗号分隔取并集；通常建议省略，由筛选配置自动推导 |
| `-t` / `--tgt_path` | 输出目录，默认当前目录 `.`；需已存在，程序不会自动创建 |
| `-o` / `--out_name` | 输出文件名（自动补 `.jsonl`）；多套规则时作为前缀 |
| `--screen-model` | LLM 筛选模型配置键（`model_config/models.json` 中的键），默认 `deepseek-flash` |
| `--screen-workers` | LLM 筛选并发线程数；不传时用模型配置的 `screen_workers`，再回退到全局默认 `8` |
| `--screen-batch-size` | 每次 LLM 请求包含多少条判定项；不传时用模型配置的 `screen_batch_size`，再回退到全局默认 `20` |
| `--screen-kind` | 兼容参数：强制指定筛选配置目录名；只能用于单套规则，且必须与规则所属配置目录一致 |
| `--no-llm-screen` | 关闭 LLM 筛选，但**不跳过**句法分析、词网、分词规则等本地分析 |
| `--extract-workers` / `--filter-workers` | 切句线程数（默认 4，0 = 自动）与规则筛选进程数（默认 1，0 = 按 CPU 核数自动，1 = 串行） |
| `--sentence-dedup-window` | 跨文件句子去重窗口：记住最近多少个初筛后唯一句的哈希；默认 `200000`（约 20–30 MiB），`0` 关闭 |
| `--limit` | 只读取输入文件的前 X 条记录（按 JSONL 行计，多个输入文件合计）；`0` 或负数表示不限制，默认 `0` |
| `--nlp-backend` | 句法后端，可选 `stanza`、`spacy`；默认取 `config.NLP_BACKEND`（`stanza`），旧 `ltp` 已移除 |
| `--nlp-device` | 后端设备，如 `cpu` / `cuda:0` |
| `--split-config` | 分词修正 JSON5 配置路径，覆盖本次运行的所有语料类型（含趋向动词）。默认按类型读取各自目录下的 `split_rules.json5`，文件缺失时跳过切分；显式传入的路径不存在则报错 |
| `--input-max-chars` | 预分块字符上限，默认 `5000` |
| `--spacy-model` / `--spacy-model-dir` / `--stanza-model-dir` | 指定 spaCy 模型名、spaCy 模型目录或 Stanza 模型目录；默认按语言和 `config` 决定 |
| `--language` | 语料语言：ISO 639（1/2/3，如 `cmn`/`eng`/`jpn`、`zho`/`chi`）、BCP 47（`zh-Hans`、`zh-Hant`、`zh-CN`、`en-US`）或项目别名（`zh`/`en`/`ja`、中文/英语/日本語等）。省略时在交互终端会询问，非 TTY 优先采用配置目录声明的 `language`，没有配置目录元数据时才回退中文 `cmn`；决定句法模型与 OMW 词网包，显式指定后会在下载模型前校验模型声明语言 |

## 进阶接口

### 旧语料迁移（2.x → v3）

旧版（2.x）主文件可用独立命令迁移，输入输出均为 UTF-8 JSONL：

```bash
python -m extract.old_results_migrate results/location_corpus.jsonl results/location_corpus_v3.jsonl --source-root .
```

- `--source-root` 解析旧 `source_file` 相对路径；已是绝对路径的保持原样。
- `--backend` 指定旧记录缺少后端证据时写入 `role_extract.tools` 的句法后端；默认读取输入旁同名 `.extract-manifest.json`，仍无证据时写 `unknown`。
- `--overwrite` 允许覆盖已存在的 `OUTPUT` 及其迁移报告；输入文件始终禁止覆盖。
- 迁移时会额外写 `<OUTPUT>.migration.jsonl` 记录无法无损恢复的原因与证据缺口。`role_extract.tools` 会优先从旧记录顶层 `backend` 或校验通过的 `.extract-manifest.json` 读取实际句法后端；仍无证据时写 `unknown`。

缺少角色证据的位置会标 `migration.incomplete=true`，只保留已有判定、**不进入下游**（`eligible_candidates` 会跳过）。旧主文件已裁掉的角色与从未写出的全失败句无法凭旧文件无损还原；需要完整候选证据时请从原文重跑 `extract`。

### 失败材料补筛（rescreen）

`rescreen` 隔离于 `extract` 主流程：读取 `extract` 产出的 v3 或旧格式 JSONL（同一文件不能混用两种格式），只挑出指定错误类型且前序角色/词网已通过的候选重新送 LLM。输出是“原有结果 + 新增补筛结果”的**总集**：输入多少行、输出就多少行且顺序不变，未命中、limit 跳过或补筛后仍失败的行按原字节保留；已经成功的 verdict 不会重跑。

```bash
python -m extract.llm_screen.rescreen results/location_corpus.jsonl \
  -f config_files/localization/extract/dependency_rules.json5 \
  -o results/location_corpus.rescreened.jsonl \
  --screen-model deepseek-flash --screen-workers 8 --screen-batch-size 20

# 显式补判其他错误类型（可重复或逗号分隔）
python -m extract.llm_screen.rescreen results/location_corpus.jsonl \
  -f config_files/localization/extract/dependency_rules.json5 \
  -o results/location_corpus.rescreened.jsonl --error-type timeout,http_5xx

# 额外按错误理由中的字面关键词选中（与 --error-type 取并集）
python -m extract.llm_screen.rescreen results/location_corpus.jsonl \
  -f config_files/localization/extract/dependency_rules.json5 \
  -o results/location_corpus.rescreened.jsonl --error-keyword 'rate limit'
```

| 参数 | 说明 |
| --- | --- |
| `input` | `extract` 标准输出 JSONL；v3 记录会先通过 `validate_record` 校验，`kind` 必须与规则配置目录一致 |
| `-f` / `--filter-config-path` | 必填；筛选规则配置，用来推导目标词表、配置目录和提示语材料 |
| `-o` / `--output` | 输出 JSONL，默认在输入旁生成 `<文件名>.rescreened.jsonl` |
| `--summary` | 统计 JSON，默认 `<输出文件名>.summary.json` |
| `--error-type` | 要补判的错误类型，可重复或逗号分隔；默认 `insufficient_balance`（402 / Insufficient Balance / 余额不足）。可选 `insufficient_balance`、`timeout`、`http_5xx`、`incomplete_batch`、`missing_fields`，`all` 表示全部内置类型 |
| `--error-keyword` | 额外按 `extractable_reason`（兼容旧 `reason`）中的字面关键词选择错误，可重复；与 `--error-type` 取并集 |
| `--screen-model` | LLM 模型配置键，默认 `deepseek-flash` |
| `--screen-workers` / `--screen-batch-size` | 并发线程数与每次请求判定项数；不传时沿用模型配置或全局默认 |
| `--screen-kind` | 强制指定配置目录名；默认按规则配置目录/文件名推断，必须与规则目录一致 |
| `--max-retries` | 覆盖模型配置里的传输层重试次数（0 表示不重试）；具体错误是否自动重试仍由重试策略决定 |
| `--limit` | 本次最多尝试多少条选中记录，`0` = 不限；适合先小样本验证 |
| `--io-batch-size` / `--progress-every` | 每次读写行数（默认 `500`）与进度打印频率（默认每 `10` 个 chunk，`0` 关闭） |
| `--resume` / `--overwrite` | 从 `<输出>.checkpoint.json` 与 `<输出>.partial` 续跑（输入/模型/配置/提示语/选择器签名不一致会拒绝）；`--overwrite` 才允许清理已有输出、partial、checkpoint 和 summary |

程序默认拒绝覆盖已有产物；输出路径也不允许覆盖输入、配置、提示语或模型密钥文件。检测到残留的 partial/checkpoint 而无 `--resume` 时同样会拒绝截断。若配置带本地推理服务，会复用已启动服务，未启动时自动拉起，且只关闭自己拉起的服务，详见[本地模型服务接入说明](../model_config/LOCAL_MODEL_SERVICE.md)。

### 按词分层抽样（word_sampler）

想先抽一小批看看各目标词的分布，用 `word_sampler` 对**已提取的** v3/旧格式语料按词分层抽样。默认同时读取 `results/direction_corpus.jsonl` 与 `results/location_corpus.jsonl`，也可以重复 `--corpus` 指定一份或多份。

```bash
# 两份默认语料各按每词 1% 抽样，写到 results/
python -m extract.word_sampler

# 换成 5%，固定种子，并给长尾词至少留 1 条
python -m extract.word_sampler --corpus results/direction_corpus.jsonl --ratio 0.05 --seed 0 --min-per-word 1

# 只统计并打印逐词计数，不落盘
python -m extract.word_sampler --dry-run

# 查看完整参数
python -m extract.word_sampler --help
```

| 参数 | 说明 |
| --- | --- |
| `--corpus` | 输入语料 JSONL，可重复；默认 `results/direction_corpus.jsonl` 和 `results/location_corpus.jsonl`，文件不存在时报错 |
| `--ratio` | 每个词抽取的比例，取值 `(0, 1]`，默认 `0.01`（按 `int(词条数 × ratio)` 下取整） |
| `--seed` | 随机种子，默认 `0`；每个词使用独立派生的随机流，同一语料与种子可复现 |
| `--min-per-word` | 每个词至少抽几条，给长尾词兜底，默认 `0`（不得为负） |
| `--out-dir` | 输出目录，默认 `results/` |
| `--vocab` | 覆盖从语料推导出的目标词表（JSON5 词条数组）；只对**一份**语料生效，与多份 `--corpus` 同用会直接报错。v3 候选记录直接使用 `candidates[]`，传入 `--vocab` 会被拒绝 |
| `--dry-run` | 只统计并打印逐词计数，不落盘 |

行为与产物：

- 仅把可进入判定流程的记录纳入抽样：v3 记录至少有一个前序阶段通过且筛选为 `pass`/`no_llm` 的候选；旧格式只接受 `true`/`no_llm`。同一文件不能混合 v3 与旧格式。
- 输出记为 `sampled_<原文件名>.jsonl`，同时写 `sampled_<原文件名去扩展名>.summary.json`。抽样记录按原顺序写出，**一条原句只写一份记录**，新增 `sampled_words`（排序后的词列表）、`source_line_no`（沿用源记录原始行号，缺失时回退当前行号）和 `line_no`（当前文件行号）。下游 `replace` 的 `pick_focus_words` 会遵守 `sampled_words`/旧 `sampled_word`，只展开被抽中词的位置。
- 汇总 JSON 含 `words` 逐词 total/sampled、`sampled_records`（按“行 × 抽样词”计）、`sampled_lines`（实际输出原句数）、`output_records`、`words_with_zero_samples`、`vocab_words_without_any_record`、`records_without_target_word` 等；`--dry-run` 也会打印同样的统计提示。
- 同名文件名默认用 `results/` 下内置配置推导目标词表；自定义文件名的旧格式语料需要显式 `--vocab`，否则会提示无法推导。输出路径与输入冲突会拒绝，输出采用原子写入；同名抽样的旧结果会被覆盖（程序会提示）。

## 词网资源与离线运行

语义闸门把空间角色的 lemma 映射到词条，再用 ILI 与 `role_lexeme.json5` 允许的根概念比对；数据来自 `wn` 客户端的 `wn.db`。资源由 [`wordnet_resources.py`](../../extract/lexeme_check/wordnet_resources.py) 统一准备，版本固定为 `omw-cmn:2.0`、`omw-en:2.0`、`omw-ja:2.0` 与跨语言索引 `cili:1.0`（**不使用 `latest`**）；中/英/日到词网的映射只在 [`language_check.py`](../../utils/corpus/language_check.py) 的 `LANGUAGE_PROFILES` 维护。非英语词网的上位关系依赖英文锚定词网 `omw-en:2.0`，`python -m utils.download.download_wn_models` 默认把它与目标语言词网、`cili:1.0` 一起准备；运行时的闸门只确保目标语言词网与锚定词网，CILI 仅由脚本安装。词网下载脚本的更多通用说明见 [`utils/download` 文档](../utils/download/README.md)。

- **自动下载**：`WordNetGate(allow_download=True)` 是默认值，首次运行缺目标词网或锚定词网会自动补齐；需要严格离线时传 `allow_download=False`，缺资源直接报错、绝不联网。命令行下严格离线请始终显式给 `--offline`。
- **只检查（验证）**：`python -m utils.download.download_wn_models --check-only --offline` 只报告各 spec 是否就绪，并跑一条「冒烟词 → ILI → 英文锚定 → 上位链」的语义探针（`WordNetGate.probe`，不受角色开关/`skip_upos` 影响）；不下载、不导入、不建库、不写 `resources.json`。有缺失或探针失败时退出码 `2`，可用于部署前自检。
- **离线准备与导入**：`--offline` 缺资源时会列出缺失 spec 并以退出码 `2` 结束；把有网机器上的 `downloads/`（或单个归档）拷来后用 `--archive` 导入，`wn.add` 对已导入的 lexicon 自动跳过，可重复执行。只加 `--archive` 不加 `--offline` 时仍会联网补齐缺少的资源，要保证不联网必须显式 `--offline`：

  ```bash
  python -m utils.download.download_wn_models --offline --data-dir D:/wn \
    --archive D:/wn_archives/omw-cmn-2.0.tar.xz \
    --archive D:/wn_archives/omw-en-2.0.tar.xz \
    --archive D:/wn_archives/cili.tsv.xz
  ```

  `downloads/` 里的文件名是 URL 哈希（无扩展名），照原样拷即可，用 `resources.json` 的 `cache` 字段确认对应关系。
- **下载与准备选项**：`python -m utils.download.download_wn_models` 按 `--language`（`cmn`/`eng`/`jpn`，也接受 `zh`/`en`/`ja`、中文名，默认 `cmn`）准备；`--data-dir` 指定数据目录（默认项目内 `wn_data/`，也可用 `WN_DATA_DIR` 环境变量覆盖）。`--bundle` 额外取回整包 `omw:2.0`（整包只是分发方式，成员是否够用仍按目标语言计划校验）；`--kind localization|direction` 选择用哪份 `role_lexeme.json5` 解析根概念（默认 `localization`）；`--no-cili` 跳过 CILI；`--retries N` 控制单个资源下载失败后的重试次数（默认 2）。成功退出码 `0`，参数/资源/校验错误退出码 `2`。
- **许可与留痕**：OMW/CILI 不是统一许可，各子词网 LICENSE 随 `downloads/` 中的 `.tar.xz`/`.xz` 分发；`resources.json` 记录 spec、候选 URL、缓存路径、SHA-256、实际导入的归档路径与哈希（`import_source`）、导入时间与 wn 版本。
- **选型说明**：不引入 Cygnet（另一套 SQLite schema，需重写查询层）或 NLTK（只到 OMW 1.4）；本链路依赖 `wn.Wordnet` 的 ILI 与上位关系 API。目前仅支持 `cmn`/`eng`/`jpn`，新增语言需同时补 `utils.corpus.language_check.LANGUAGE_PROFILES` 与（可选）冒烟词。

## 开发与扩展

对外配置与提示词：

- 规则、词表、分词修正与角色词表：`../../config_files/localization/extract/` 与 `../../config_files/direction/extract/`（例如 `dependency_rules.json5`、`vocab.json5`、`role_lexeme.json5`，以及方位词目录的 `split_rules.json5`）。编写规则见 [`dependency_rules` 指南](../config_files/dependency_rules.md)，角色语义配置见 [`role_lexeme` 指南](../config_files/role_lexeme.md)，配置目录总览见[配置文件说明](../config_files/README.md)。
- 筛选提示词：`../../system_prompt/extract/`，约定与可调项见 [`system_prompt` 说明](../system_prompt/README.md)。
- 完整流水线编排与阶段接口见 [`pipeline` 说明](../pipeline/README.md) 与[阶段迁移说明](../archive/stage-migration.md)。

核心实现入口（仅保留扩展时最常用的链接）：

| 位置 | 负责什么 |
| --- | --- |
| [`extract/cli.py`](../../extract/cli.py)、[`extract/sentence_extract.py`](../../extract/sentence_extract.py)、[`extract/runner.py`](../../extract/runner.py) | 参数解析、规则加载、输出规划，串联预分块、后端分析、规则筛选、候选记录与写出 |
| [`extract/sentence_split.py`](../../extract/sentence_split.py)、[`extract/role_extract/rule_config.py`](../../extract/role_extract/rule_config.py) | 预分块/切句/词表初筛（保留原文空白），以及规则与词表的发现/校验 |
| [`extract/lexeme_check/wordnet_resources.py`](../../extract/lexeme_check/wordnet_resources.py)、[`extract/lexeme_check/semantic_gate.py`](../../extract/lexeme_check/semantic_gate.py) | OMW 词网下载、离线导入、`resources.json` 清单、就绪校验与词网语义闸门 |
| [`extract/llm_screen/sentence_screening.py`](../../extract/llm_screen/sentence_screening.py) | 逐词 LLM 筛选、判定状态与请求组批（`replace` 等模块复用） |
| [`extract/llm_screen/rescreen.py`](../../extract/llm_screen/rescreen.py)、[`extract/old_results_migrate.py`](../../extract/old_results_migrate.py) | 失败材料补筛，以及 2.x 主文件向 v3 的迁移 |
| [`extract/word_sampler.py`](../../extract/word_sampler.py)、[`extract/records.py`](../../extract/records.py) | 按词分层抽样、v3 记录契约与候选准入 |

检查提取结果可交给 [extract 离线分析工具](../analyze_tools/extract/README.md)；原句进入 [replace](../replace/README.md) 后，缺少完整判定的目标词还会自动补筛。

## 注意事项与排错

- **覆盖风险**：独立入口可能静默重写同名输出，不会像 `replace`、`annotate` 那样要求 `--overwrite`；正式运行前请确认 `-t` 和 `-o` 路径，或先备份已有结果。
- **本地资源不是可选项**：Stanza / spaCy 模型会在首次真正需要时按配置目录的 `language`（或 `--language`）自动下载到 `stanza_models/` / `spacy_models/`；也可预先运行 `python -m utils.download.download_stanza_models`、`python -m utils.download.download_spacy_models`。`--language` 接受 ISO 639（1/2/3，如 `cmn`/`eng`/`jpn`、`zho`/`chi`）、BCP 47 与项目别名（见 [`language_check.py`](../../utils/corpus/language_check.py) 的 `LANGUAGE_ALIASES`）；显式指定 `--language` 时必须与配置目录的 `language` 一致；下载前会校验模型声明语言，不一致直接报错。若 spaCy 官方 meta 不可达或损坏，只打印警告并继续下载，发布前仍用解压出的 `config.cfg`/`meta.json` 强校验，校验失败不会写入模型目录。词网资源的准备、校验与离线开关见上文「词网资源与离线运行」；**`--no-llm-screen` 不能绕过这些本地资源依赖**。
- **输出目录不存在**：`-t` 指向的目录必须事先创建；错误信息会提示 `输出目录 ... 不存在，请先创建`。目录传成文件也会报错。
- **分词变化会移词位**：调整分词模型或切分配置可能改变 token 下标，相关语料应重新提取，不要混用新旧词位。按配置目录读取各自的 `extract/split_rules.json5`；目录没有这张表时跳过切分。显式 `--split-config` 会覆盖本次运行的所有类型，路径不存在仍报错。旧 LTP 模型、表达式规则与联合词表缓存均已移除，`--nlp-backend ltp` 会明确拒绝；迁移工具 `python -m extract.old_results_migrate` 可在无 LTP 环境启动。
- **LLM 被跳过时产物含义**：使用 `--no-llm-screen` 或提示语为空时，筛选块会是 `no_llm` 而非 `pass`，不会冒充模型通过；下游 `replace` 若启用模型可以补筛，`annotate` 不会把未检查句对当合格输入。若模型余额/网络出错，用 `rescreen` 对指定错误类型补筛，不要手改状态字段。
- **`--limit` 按输入行计**：多文件时是合计前 X 行，且发生在切句之前；想限制输出句数或固定随机子集，请在提取完成后用 `replace --limit` 或 `word_sampler` 处理。
- **统计不要混加**：主文件候选、`<输出名>.rejected.jsonl` 拒绝事件与 `log/` 日志是不同口径；核对候选数时以主文件与 manifest 的 `candidate_counts` 为准，拒绝明细用于排查为什么某些片段没进入主文件。
- **按词抽样后再替换**：使用 `extract.word_sampler` 产出的语料进入 `replace` 时，下游只展开 `sampled_words` 中抽中的词的位置；若想覆盖整句所有可用目标词，直接使用未抽样的主语料。
- **相关工具与排错路径**：查看逐词判定与分布用 [extract 离线分析工具](../analyze_tools/extract/README.md)；替换后的差异与 CSV 导出用 [replace 离线工具](../analyze_tools/replace/README.md)；模型 API 密钥和本地服务接入见[凭证管理](../credentials_manage/README.md)与[本地模型服务接入说明](../model_config/LOCAL_MODEL_SERVICE.md)。
