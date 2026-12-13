# extract：从原始文章中提取候选句

本模块从中文文章中找出包含**方位词**或**趋向动词**的句子，记录目标词位置、空间角色和筛选依据，供下一步构建句对。

[返回项目说明](../README.md) · [下一步：replace](../replace/README.md)

## 主要功能

- 按标点和空白切句，过滤不符合长度要求的片段。
- 用词表和 LTP 分析结果匹配语言学规则，定位句中的目标词。
- 整理“目标物、参照物、动词”等空间角色，并用 Open Multilingual Wordnet 检查其语义。
- 通过大语言模型（LLM）检查目标词所在句子的句法语义、空间义与自洽性。
- 保存候选句、逐词判定和提取统计，便于复查或补筛。

## 实现流程

```text
原始文章 JSONL
  → 切句、长度过滤
  → 词表初筛、窗口内去重
  → LTP 分词、词性与依存分析
  → JSON5 规则匹配
  → 空间角色整理、词网语义检查
  → LLM 逐词筛选
  → 原句 JSONL + 提取日志
```

1. **先用低成本条件缩小范围**：读取文章的 `content` 字段，按句末标点及空白切分，默认保留 10–1000 字符的片段。初筛词表通常从规则自动推导；去重只记住有限窗口内的原句，不保证全语料去重。
2. **再用句法规则定位**：LTP 提供分词、词性、句法依存（DEP）和语义依存（SDP）结果。规则树组合词汇、词性与依存条件，并保留命中位置和匹配树，而不只是返回“通过/不通过”。
3. **整理空间角色**：方位词默认检查目标物和参照物；趋向动词默认只检查目标物，动词、参照物仍会记录。Stanza / spaCy 用角色中心词的 lemma 查询，旧 LTP 用中文表面词。默认跳过 `PROPN`、`PRON`，查不到义项时标为“疑惑”并放行。如何选择英文根词、调整各角色的检查范围和复查判定路径，见 [`role_lexeme.json5` 编写指南](../config_files/role_lexeme.md)。
4. **最后调用模型**：一次请求可包含多个“句子＋目标词”判定项，多个请求可并发执行。这种组批不是供应商的原生 Batch API。

为减少重复计算，LTP 结果按句缓存并批量预填充；切句、规则筛选与 LLM 等待之间使用有界预取，避免把全部原文同时放进内存。入口会自动选择 Windows 或非 Windows 执行器，用户命令不变。

## 输入与输出

**输入**：单个 JSONL 文件，或目录直属的 `*.jsonl` 文件。每行是一篇文章，例如：

```json
{"content": "小猫正安静地趴在桌子下面，桌子上放着一本书。"}
```

**输出**：每行一个原句，结构版本为 `schema_version="3.0"`，主要信息如下。

| 字段 | 含义 |
| --- | --- |
| `version`、`schema_version`、`kind` | 写出程序版本、语料结构版本、`direction`/`localization` |
| `sentence`、`tokens` | 原始句子（含空白）与分词后的非空白 token 列表 |
| `sources` | `source_file`（绝对路径）、`source_line_no`、`source_document_no`、`sentence_span` |
| `candidates[]` | 本句发现的每个目标词位置；`index` 是候选序号，`token_index` 是分词下标，`span` 是字符区间 |
| `candidates[].role_extract` | `status`、实际句法后端 `tools`、`roles`（figure/ground/event）、`rule` |
| `candidates[].lexeme_check` | 词网检查三态 `status` 与逐角色 `records` |
| `candidates[].screening` | `status`、`grammar_semantic`（句法语义是否合理）及 `grammar_semantic_reason`、`extractable`（空间义与空间自洽）及 `extractable_reason` |
| `candidates[].attempts` | 规则/变体回退过程，保留每次结构解与检查结果 |

`screening.status` 分为 `pass`、`fail`、`skip`、`no_llm`、`limit`、`error`。**保存下来不等于筛选合格**：只有 `role_extract` 与 `lexeme_check` 都通过、且筛选为 `pass`/`no_llm` 的候选才进入抽样、替换与标注；`skip` 表示前序步骤未通过。同一句里一个位置出错不会阻塞其他已通过位置。提取结束后另在项目根目录的 `log/` 中写入统计日志。

拒绝明细仍写入 `<输出名>.rejected.jsonl`（超长块、句长过滤、零锚点及锚点级失败），manifest 的 `candidate_counts` 按筛选状态汇总主文件候选；拒绝事件不能与主文件候选相加。

旧版（2.x）主文件可用独立命令迁移；`role_extract.tools` 会优先从旧记录顶层 `backend` 或同名校验通过的 `.extract-manifest.json` 取实际句法后端，仍无证据时写 `unknown`。缺少角色证据的位置会标 `migration.incomplete=true`，只保留已有判定、不进入下游：

```bash
python -m extract.old_results_migrate results/location_corpus.jsonl results/location_corpus_v3.jsonl --source-root .
```

旧主文件已裁掉的角色与从未写出的全失败句无法凭旧文件无损还原，需要完整候选证据时请从原文重跑 `extract`。

## 使用示例

先完成[环境与模型配置](../README.md#环境安装与运行准备)。以下命令均在**仓库根目录、已激活的虚拟环境**中执行；`my-model` 是本地密钥配置中的模型键，`data/raw.jsonl` 是自备输入，`results/` 是本地输出目录。

```bash
# 独立入口要求输出目录已存在
python -c "from pathlib import Path; Path('results').mkdir(exist_ok=True)"

# 提取方位词句子，并调用模型筛选
python -m extract data/raw.jsonl -f config_files/localization/dependency_rules.json5 -t results -o location_corpus --screen-model my-model

# 提取趋向动词句子，暂不调用 LLM（仍执行句法分析与词网语义检查）
python -m extract data/raw.jsonl -f config_files/direction/dependency_rules.json5 -t results -o direction_corpus --no-llm-screen

# 查看完整参数
python -m extract --help
```

### 常用参数

| 参数 | 用途 |
| --- | --- |
| `-f` / `--filter_config_path` | 必须显式选择规则；Stanza / spaCy 使用 `dependency_rules.json5`，旧 `*_expressions.json5` 需配合 `--nlp-backend ltp`。重复传入可同时运行多套规则 |
| `-v` / `--vocab_config_path` | 覆盖初筛词表，通常建议省略以自动推导 |
| `-t`、`-o` | 输出目录和文件名；文件名自动补 `.jsonl` |
| `--screen-model` | LLM 筛选模型键 |
| `--language` | 语料语言：ISO 639（1/2/3）、BCP 47（`zh-Hans`、`zh-Hant`、`zh-CN`、`en-US`）或项目别名；显式指定时会在下载模型前校验模型声明语言；spaCy 官方元数据不可达时仅告警，下载后以本地 `config.cfg`/`meta.json` 强校验 |
| `--screen-workers`、`--screen-batch-size` | 请求并发数和每请求的判定项数 |
| `--extract-workers`、`--filter-workers` | 切句线程数、规则筛选进程数，默认分别为 4、1 |
| `--sentence-dedup-window` | 默认记住最近 200000 个初筛后唯一句的哈希；`0` 关闭 |
| `--limit` | 只读取输入文件的前 X 条记录（按 JSONL 行计，多个输入文件合计）；`0` 或负数表示不限制 |
| `--no-llm-screen` | 跳过 LLM 筛选，不跳过本地分析 |

单套规则未指定 `-o` 时，输出为 `filtered_sentences.jsonl`；多套规则各写一个文件，`-o` 会作为文件名前缀。

## 代码导航

| 文件 | 负责什么 |
| --- | --- |
| [`cli.py`](cli.py)、[`sentence_extract.py`](sentence_extract.py) | 解析参数、加载规则、规划输出并选择平台执行器 |
| [`entry_in_linux.py`](entry_in_linux.py)、[`entry_in_win.py`](entry_in_win.py) | 串联流式读取、规则筛选、组批与写出 |
| [`sentence_split.py`](sentence_split.py) | 两个平台共用的切句与词表初筛 |
| [`sentenceFilters.py`](sentenceFilters.py) | 规则树解析、匹配及命中解释 |
| [`sentenceTable.py`](sentenceTable.py)、[`locative_split.py`](locative_split.py) | 分析缓存（按语料类型隔离切分）、旧 LTP 链路的方位词后缀切分 |
| [`localization_grounding.py`](localization_grounding.py)、[`direction_grounding.py`](direction_grounding.py)、[`semantic_gate.py`](semantic_gate.py) | 空间角色整理与词网语义检查（role_lexeme.json5 驱动） |
| [`wordnet_resources.py`](wordnet_resources.py) | OMW 词网下载、离线导入、`resources.json` 清单与就绪校验 |
| [`sentence_screening.py`](sentence_screening.py) | 逐词 LLM 筛选、判定状态与请求组批 |
| [`extraction_log.py`](extraction_log.py)、[`screening_metrics.py`](screening_metrics.py) | 提取漏斗统计与筛选指标 |
| [`record_limit.py`](record_limit.py) | `--limit` 的跨文件记录额度 |
| [`word_sampler.py`](word_sampler.py)、[`rescreen.py`](rescreen.py) | 按词抽样，以及对失败条目定点补筛 |
| [`local_model_service.py`](local_model_service.py) | 本地推理服务的自动启停，详见[接入说明](../LOCAL_MODEL_SERVICE.md) |

规则和词表位于 [`config_files/localization/`](../config_files/localization/) 与 [`config_files/direction/`](../config_files/direction/)，筛选提示词位于 [`system_prompt/extract/`](../system_prompt/extract/)。

## 注意事项

- **独立入口可能重写同名输出**，不会像 `replace`、`annotate` 那样要求 `--overwrite`；正式运行前请确认输出路径。
- Stanza / spaCy 模型会在首次真正需要时按 `--language` 自动下载到 `stanza_models/` / `spacy_models/`；也可预先运行根目录的 `download_stanza_models.py`、`download_spacy_models.py`。`--language` 接受 ISO 639（1/2/3，如 `cmn`/`eng`/`jpn`、`zho`/`chi`）、BCP 47 与项目别名（见 `language_check.py` 的 `LANGUAGE_ALIASES`）；显式指定 `--language` 时，下载前会读取 Stanza 资源清单或 spaCy 官方模型元数据校验模型语言，不一致直接报错；若 spaCy 官方 meta 不可达或损坏，只打印警告并继续下载，发布前仍用解压出的 `config.cfg`/`meta.json` 强校验，校验失败不会写入模型目录。`--refresh-resources` 是 `download_stanza_models.py` 的参数（不是 `extract` 参数），会先刷新 Stanza 清单，再按刷新后的清单校验。词网资源的准备、校验与离线开关见下文「词网资源与离线运行」；LTP 模型仍需本地准备，`--no-llm-screen` 不能绕过这些依赖。
- 调整分词模型或后缀切分配置可能改变 token 下标，相关语料应重新提取，不要混用新旧词位。新链路按语料类型读取各自配置目录下的 `split_rules.json5`（方位词 `config_files/localization/`、趋向动词 `config_files/direction/`）；某类目录没有这张表时静默跳过切分。显式 `--split-config` 会覆盖本次运行的所有类型，路径不存在仍报错；仅 stanza/spacy 链路读取，旧 `--nlp-backend ltp` 链路不读取。
- 检查结果可交给 [extract 离线分析工具](../analyze_tools/extract/README.md)；原句进入 [replace](../replace/README.md) 后，缺少完整判定的目标词还会补筛。

### 词网资源与离线运行

语义闸门把空间角色的 lemma 映射到词条，再用 ILI 与 `role_lexeme.json5` 允许的根概念比对；数据来自 `wn` 客户端的 `wn.db`。资源由 [`wordnet_resources.py`](wordnet_resources.py) 统一准备，版本固定为 `omw-cmn:2.0`、`omw-en:2.0`、`omw-ja:2.0` 与跨语言索引 `cili:1.0`（不使用 `latest`）；中/英/日到词网的映射只在 [`language_check.py`](../language_check.py) 的 `LANGUAGE_PROFILES` 维护。非英语词网的上位关系依赖英文锚定词网 `omw-en:2.0`，`download_wn_models.py` 默认把它与目标语言词网、`cili:1.0` 一起准备；运行时的闸门只确保目标语言词网与锚定词网，CILI 仅由脚本安装。

- **自动下载**：`WordNetGate(allow_download=True)` 是默认值，首次运行缺目标词网或锚定词网会自动补齐；需要严格离线时传 `allow_download=False`，缺资源直接报错、绝不联网。
- **只检查**：`python download_wn_models.py --check-only --offline` 只报告各 spec 是否就绪，并跑一条「冒烟词 → ILI → 英文锚定 → 上位链」的语义探针（`WordNetGate.probe`，不受角色开关/`skip_upos` 影响）；不下载、不导入、不建库、不写 `resources.json`。有缺失或探针失败时退出码 2。
- **离线导入**：`--offline` 缺资源时会列出缺失 spec 并以退出码 2 结束；把有网机器上的 `downloads/`（或单个归档）拷来后用 `--archive` 导入，`wn.add` 对已导入的 lexicon 自动跳过，可重复执行。只加 `--archive` 不加 `--offline` 时仍会联网补齐缺少的资源，要保证不联网必须显式 `--offline`：

  ```bash
  python download_wn_models.py --offline --data-dir D:/wn \
    --archive D:/wn_archives/omw-cmn-2.0.tar.xz \
    --archive D:/wn_archives/omw-en-2.0.tar.xz \
    --archive D:/wn_archives/cili.tsv.xz
  ```

  `downloads/` 里的文件名是 URL 哈希（无扩展名），照原样拷即可，用 `resources.json` 的 `cache` 字段确认对应关系。
- **其它开关**：`--bundle` 额外取回整包 `omw:2.0`（整包只是分发方式，成员是否够用仍按目标语言计划校验）；`--kind localization|direction` 选择用哪份 `role_lexeme.json5` 解析根概念（默认 `localization`）；`--no-cili` 跳过 CILI；`--retries N` 控制可恢复网络错误的退避重试次数（默认 2）。成功退出码 0，参数/资源/校验错误退出码 2。
- **许可与留痕**：OMW/CILI 不是统一许可，各子词网 LICENSE 随 `downloads/` 中的 `.tar.xz`/`.xz` 分发；`resources.json` 记录 spec、候选 URL、缓存路径、SHA-256、实际导入的归档路径与哈希（`import_source`）、导入时间与 wn 版本。数据目录可用 `WN_DATA_DIR` 或 `--data-dir` 覆盖。
- **选型**：不引入 Cygnet（另一套 SQLite schema，需重写查询层）或 NLTK（只到 OMW 1.4）；本链路依赖 `wn.Wordnet` 的 ILI 与上位关系 API。目前仅支持 `cmn`/`eng`/`jpn`，新增语言需同时补 `language_check.LANGUAGE_PROFILES` 与（可选）冒烟词。
