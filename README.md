# 汉语空间语义语料构建与评测流水线

面向汉语空间语言研究（**方位词 `localization`** 与 **趋向动词 `direction`**）的语料抽取、句对构建、空间语义标注与模型评测工具集。

本仓库结合 **LTP 句法/语义分析**、**JSON5 规则树**、**Open Multilingual Wordnet 语义约束** 与 **LLM 结构化推理**，把原始中文文本加工为可用于语言学分析与模型评测的句对语料。

---

## 目录

- [一图看懂流程](#一图看懂流程)
- [环境安装与运行准备](#环境安装与运行准备)
- [快速开始](#快速开始)
- [流水线与四大模块用法](#流水线与四大模块用法)
  - [填写角色词网配置](#填写角色词网配置)
- [离线分析与常用工具](#离线分析与常用工具)
- [仓库结构](#仓库结构)
- [常见坑点与延伸文档](#常见坑点与延伸文档)

---

## 一图看懂流程

仓库包含四个核心模块。前三个阶段由 [`pipeline.py`](pipeline.py) 串联执行，[`evaluate/`](evaluate/) 作为独立评测入口运行：

```text
原始文本 JSONL ({"content": "..."})
   │
   ▼ 1. extract   切句 ─▶ 词表初筛 ─▶ LTP 分析 ─▶ 规则 & 词网筛选 ─▶ LLM 逐词筛选
   │              产出：候选原句 JSONL（含目标词三元组与筛选状态）
   ▼ 2. replace   单位置机械替换（alter_rules.json5）─▶ LLM 双侧句法语义与空间义检查
   │              产出：候选句对 JSONL（pair_schema_version = "1.0"）
   ▼ 3. annotate  准入合格句对 ─▶ 空间特征 ─▶ 图式匹配 ─▶ 同义判断 / 多模型投票
                  产出：正式标注 JSONL（schema_version = "1.3"）+ CSV + Summary
   │
   ├──▶ 4. evaluate       以 annotate 结果为参考，对模型运行 0–4 五档同义一致性评测
   └──▶ analyze_tools     离线导出 CSV、Stanza/spaCy 句法分析、对比多轮运行差异（不调用 LLM）
```

### 支持的两类研究对象

所有命令需通过 `--corpus-type` 明确指定研究对象（**不根据文件名自动判断**）：

| 研究对象 | `--corpus-type` 可选值（英文不区分大小写） | 配置目录 | 当前就绪状态 |
| --- | --- | --- | --- |
| **方位词**（默认） | `方位词`、`localization`、`location`、`loc` | [`config_files/localization/`](config_files/localization/) | 抽取、替换、特征、图式、判定表均已配置 |
| **趋向动词** | `趋向动词`、`direction`、`dir`、`direction_verb` | [`config_files/direction/`](config_files/direction/) | 仅完成抽取词表与规则；`alter_rules.json5`、`feature_classes.json5`、`schema_table.json5`、`judge_table.csv`、`judge_examples.json5` 当前为空骨架，**跑完整替换/标注前需自行补齐** |

---

## 环境安装与运行准备

### 1. 安装依赖

- **环境要求**：Python `>=3.11,<3.12`（见 [`.python-version`](.python-version)），支持 Linux `x86_64`/`aarch64`、Windows `x86_64`、macOS `arm64`（见 [`pyproject.toml`](pyproject.toml)）。
- **必须从仓库根目录运行**：项目未打包为系统命令（`package = false`），请始终在根目录执行脚本或模块。

**方式 A：使用 `uv`（推荐）**

```bash
uv sync --locked --extra llm
```

`uv sync` 会创建 `.venv` 但不会自动激活终端。后续命令可二选一：
- 不激活终端，直接在命令前加 `uv run --extra llm`（如 `uv run --extra llm python -m extract --help`）；
- 先激活环境再直接用 `python`：Linux/macOS 执行 `source .venv/bin/activate`，Windows PowerShell 执行 `.\.venv\Scripts\Activate.ps1`。

**方式 B：使用 `venv` + `pip`**

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

> **提示**：[`requirements.txt`](requirements.txt) 中的 CUDA/Triton 依赖带有 Linux `x86_64` 标记，跨平台安装时请勿删除。以下示例默认你**已激活 `.venv`**。

### 2. 准备模型、词典与 API Key

以下四项未随 Git 分发（见 [`.gitignore`](.gitignore)），首次运行前需在本地准备好：

1. **LTP 句法模型**：默认加载项目根目录的 `LTP_model/base2`；也可设置环境变量 `LTP_MODEL_PATH` 指向本地模型目录或 Hugging Face 名称（如 `LTP/base`）。默认使用 CPU，如需 GPU 请修改 [`config.py`](config.py) 的 `LTP_DEVICE`（支持 `cpu`/`gpu`/`cuda`/`auto`，不读取环境变量；指定 CUDA 但不可用时会直接报错）。
2. **Open Multilingual Wordnet 词网**（`extract` 语义闸门使用；版本固定，不使用 `latest`）：
   ```bash
   python download_wn_models.py                    # 默认中文：omw-cmn:2.0 + omw-en:2.0 + cili:1.0
   python download_wn_models.py --language eng     # 英语：omw-en:2.0 + cili:1.0（自动去重）
   python download_wn_models.py --language jpn     # 日语：omw-ja:2.0 + omw-en:2.0 + cili:1.0
   python download_wn_models.py --bundle           # 额外取回整包 omw:2.0（多种语言）
   ```
   数据默认放在 `wn_data/`，可用 `WN_DATA_DIR` 或 `--data-dir` 覆盖：`wn.db` 是导入后的 SQLite 库，`downloads/` 保留原始归档（同时是各子词网 LICENSE 的载体），`resources.json` 记录来源清单（spec、候选 URL、缓存路径、实际导入归档与 SHA-256、导入时间、wn 版本）。`extract` 首次运行缺资源仍会自动下载（`WordNetGate(allow_download=True)` 默认，补齐目标语言词网与英文锚定词网；CILI 由 `download_wn_models.py` 安装）；需要严格离线时传 `allow_download=False`，或先运行上面的下载命令。脚本结束前会跑一条「冒烟词 → ILI → 英文锚定 → 上位链」的语义探针，探针不过即退出码 2。

   无外网服务器：在有网机器跑一次上面的命令，把 `wn_data/downloads/` 整个目录拷过去（文件名是 URL 哈希、没有扩展名，照原样拷即可；对照 `resources.json` 里每个资源的 `cache` 字段可以确认哪个文件对应哪个 spec），再用 `--offline --archive` 导入。`wn.add` 对已导入的 lexicon 自动跳过，可重复执行：
   ```bash
   python download_wn_models.py --offline --data-dir D:/wn \
     --archive D:/wn_archives/omw-cmn-2.0.tar.xz \
     --archive D:/wn_archives/omw-en-2.0.tar.xz \
     --archive D:/wn_archives/cili.tsv.xz
   ```
   只加 `--archive` 而不加 `--offline` 时，仍会联网补齐计划里缺少的资源；要保证不联网必须显式 `--offline`。整包归档只在联网端用过 `--bundle` 才会缓存，直接拷文件导入时不必加 `--bundle`。脚本不做字节级断点续传：`wn` 只复用完整缓存并重下失败文件，脚本对可恢复网络错误做有限次退避重试；`--check-only --offline` 只检查资源与语义探针，不联网、不建库、不写清单。
3. **Stanza / spaCy 句法模型**：`extract` 新链路首次真正需要模型时会自动下载到
   `stanza_models/` / `spacy_models/`；也可提前手动准备：
   ```bash
   python download_stanza_models.py --language cmn
   python download_spacy_models.py --language cmn
   ```
   `--language` 接受 ISO 639（1/2/3，如 `cmn`/`eng`/`jpn`、`zho`/`chi`）、BCP 47（`zh-Hans`、`zh-Hant`、`zh-CN`、`en-US`）
   和项目别名（`zh`/`en`/`ja`、`中文`/`英语`/`日本語` 等），可用写法见
   [`language_check.py`](language_check.py) 的 `LANGUAGE_ALIASES`。显式指定 `--language` 时，
   下载前会读取 Stanza 资源清单或 spaCy 官方模型元数据，校验模型声明语言；不一致会直接报错，
   不会先下载权重。若 spaCy 官方 meta 不可达或损坏，只打印警告并继续下载，发布前仍用解压出的
   `config.cfg`/`meta.json` 强校验，校验失败不会写入模型目录。`--refresh-resources` 是
   `download_stanza_models.py` 的参数（不是 `extract` 参数），会先刷新 Stanza 清单，再按
   刷新后的清单校验。
   两个目录均可分别用 `STANZA_MODEL_DIR` / `SPACY_MODEL_DIR` 覆盖。
4. **LLM 接口配置**：复制 [`model_config/api_keys.example.json`](model_config/api_keys.example.json) 为 `model_config/api_keys.json` 并填写真实服务信息：
   ```json
   {
     "my-model": {
       "model_name": "实际模型ID",
       "provider": "deepseek",
       "base_url": "https://your-endpoint.example/v1",
       "api_key": "YOUR_API_KEY",
       "timeout": 120,
       "max_retries": 6
     }
   }
   ```
   - 命令行 `--model` / `--models` / `--screen-model` 传的是这里的**字典键**（如 `"my-model"`）。
   - 代码默认模型键为 `deepseek-flash`（示例文件未内置，请自行添加或在命令行显式传入自己的键）。
   - 默认不发送 `temperature`（由 [`config.py`](config.py) 的 `LLM_TEMPERATURE_ENABLED = False` 统一控制）；若需在 `extract`/`replace` 中自动启停本地服务（仅 POSIX），见 [`LOCAL_MODEL_SERVICE.md`](LOCAL_MODEL_SERVICE.md)。

---

## 快速开始

以**方位词（`localization`）**为例，三步完成端到端预检与运行：

### 第 1 步：准备输入 JSONL

每行需包含 **`content`** 字段（注意不是 `text`），保存为本地文件（如 `data/raw.jsonl`）：

```json
{"content": "小猫正安静地趴在桌子下面，桌子上放着一本书。"}
{"content": "图书馆大楼北面是一片草坪，教学楼就在操场东边。"}
```

### 第 2 步：预检命令（`--dry-run` 不调用模型）

```bash
# Bash (Linux / macOS / Git Bash)
python pipeline.py \
  --source data/raw.jsonl \
  --corpus-type localization \
  --extract-model my-model \
  --replace-model my-model \
  --annotate-args '["--model", "my-model", "--limit", "10", "--batch", "off"]' \
  --dry-run
```

```powershell
# Windows PowerShell 5.1（单行写法，JSON 数组内双引号需用 \" 转义；PowerShell 7.3+ 直接用 '["--model", ...]'）
python pipeline.py --source data/raw.jsonl --corpus-type localization --extract-model my-model --replace-model my-model --annotate-args '[\"--model\", \"my-model\", \"--limit\", \"10\", \"--batch\", \"off\"]' --dry-run
```

> 后文 `\` 折行命令均以 Bash 为例；Windows 用户可合并为单行，或直接使用下节的 `--config` JSON5 配置文件免去命令行引号转义。

### 第 3 步：正式运行

去掉 `--dry-run` 即可依次执行 `extract → replace → annotate`，默认结果输出在 `results/`：
- 提取原句：`results/location_corpus.jsonl`
- 替换句对：`results/location_pairs.jsonl`
- 空间标注：`results/location_annotated.jsonl`（同步生成 `.csv` 与 `.summary.json`）

---

## 流水线与四大模块用法

### 端到端编排（`pipeline.py`）

[`pipeline.py`](pipeline.py) 按固定顺序 `extract → replace → annotate` 执行，可用 `--from-stage` / `--to-stage` 截取连续片段（不能反向或跳过中间阶段）。某阶段退出码非零时立即中止，已完成的产物保持保留：

```bash
# 仅提取
python pipeline.py --from-stage extract --to-stage extract --source data/raw.jsonl --extract-model my-model

# 从已有原句接着跑替换和标注
python pipeline.py --from-stage replace --to-stage annotate --extracted results/location_corpus.jsonl --replace-model my-model --annotate-args '["--model", "my-model"]'

# 使用 JSON5 配置文件（参考并复制 pipeline_config/full.example.json5 后修改路径与模型）
python pipeline.py --config path/to/your_pipeline.json5 --corpus-type localization --dry-run
```

关键约定：
- **路径与覆盖**：各阶段输出文件须以小写 `.jsonl` 结尾；预检通过后会自动创建 `extract` 输出目录。默认拒绝覆盖已存在输出（含 CSV/summary/多模型原始文件），需加 `--overwrite`，且绝不允许输入与输出指向同一文件。
- **透传参数（`--*-args`）**：须为合法 JSON 字符串数组，且不能覆盖流水线托管的路径/词性参数；涉及路径规划的选项（如 `--out-file`、`--batch-cache`、`--graph`、`--vocab_config_path`、`--alter-rules`、`--print-prompt`）须写全名，不能缩写。
- **`--config` 模式**：配置内相对路径按**该文件所在目录**解析；`allow_retry` 支持 `true`/`false`/`null` 三态，`vocab_config_path` 可写字符串或数组，`annotate.out_dir` 与 `out_file` 二选一。`--corpus-type` 与 `--overwrite` 仍从 CLI 传入，且不能再混用 `--source`、`--extracted`、`--pairs`、`--output`、`--filter-config`、`--extract-model`、`--replace-model`、`--annotation-engine` 或 `--*-args`。

### 四大模块独立入口

所有模块支持 `python -m <模块>`（与 `python <模块>` 等价），`--help` 极快且不加载 LTP/PyTorch。
点击下表的模块名，可查看各模块的主要功能、实现流程、使用示例与代码导航。

| 模块 | 主要作用 | 典型命令 | 核心注意点 |
| --- | --- | --- | --- |
| **[`extract`](extract/README.md)** | 切句、LTP/Stanza/spaCy 分析、规则 & 词网过滤、LLM 初筛 | `python -m extract data/raw.jsonl -f config_files/localization/dependency_rules.json5 -t results -o location_corpus --screen-model my-model` | `-f` 必填；独立运行时 `-t` 目录须已存在并允许重写；主文件按候选落盘，`candidates[].screening.status` 为 `pass`/`fail`/`skip`/`no_llm`/`limit`/`error`，只有前序 `pass` 且筛选 `pass`/`no_llm` 的位置进入下游；旧语料用 `python -m extract.old_results_migrate` 显式迁移 |
| **[`replace`](replace/README.md)** | 按 `alter_rules.json5` 单位置机械替换并做双侧检查 | `python -m replace --corpus results/location_corpus.jsonl --corpus-type localization --out-file results/location_pairs.jsonl --model my-model` | 默认拒绝覆盖（需 `--overwrite`）；`--limit` 默认限制**可用原句数**（在 `aligned` + `--reference-level verdict` 下按展开的 verdict 计数）；支持 `sequential`/`random`/`proportional`/`aligned`；`--no-llm` 产物不可入标注 |
| **[`annotate`](annotate/README.md)** | 抽取空间特征、匹配图式并做同义判断或投票 | `python -m annotate --graph pair --corpus results/location_pairs.jsonl --corpus-type localization --model my-model --limit 100 --batch off` | 正式图默认 `--limit`：`pair`(100)、`synonym`(100)、`all_in_one`(1)，禁传 `0`（仅 `aligned` 省略时对齐全量）；兼容 `--engine staged\|all-in-one` 与 `python -m annotate.all_in_one`；下游只采纳 `admission.is_admitted=true` 记录 |
| **[`evaluate`](evaluate/README.md)** | 以 `annotate` 结果为参考，对模型做五档同义评测 | `python -m evaluate --corpus results/location_annotated.jsonl --corpus-type localization --models my-model --step 0 --limit 100 --batch off` | `--step` 0~4：0 直接判断，1/2 单次全标注（禁/启用查表），3/4 分步标注（禁/启用查表）；默认跑全量（`--limit 0` 为 0 条）；参考标签并非人工金标准，参与投票的模型结果会偏乐观 |

**`annotate` 补充说明**：
- **结构化错误重试**：`pair` / `synonym` 默认允许补发，`all_in_one` 默认禁止，可用 `--allow-retry` / `--no-allow-retry` 显式覆盖。
- **单模型 vs 多模型投票**：`--model A` 或 `--models A` 直接写入目标文件（不建 `.models/`）；`--models A B ...` 按 `voting_weight` 加权投票，将各模型原始结果存入 `<输出主名>.models/`，最终沿用代表模型完整记录（平票/无效票记 `discarded`，缺票转人工复核）。未传 `--out-file` 时输出至 `--out-dir`（默认 `results/<图前缀>/`）。
- **1.3 契约与抽样**：跨文件溯源请使用稳定的 `sentence_id` / `candidate_key`（四段 `id` 仅本次输入内有效）；`synonym` 的特征/图式准入为 `not_applicable`；`proportional` 按无向关注词对分层（`上-下` 与 `下-上` 同层）。
- **诊断图（`single` / `alter_check`）**：读取 `extract` 原句 JSONL，仅可在 `python -m annotate --graph single|alter_check --corpus <原句.jsonl>` 独立运行，不被 `pipeline.py` 编排。

**常用补充子命令**：
- 离线预览提示词（不调模型、不读密钥）：`python -m annotate --graph pair --corpus results/location_pairs.jsonl --print-prompt`
- 导入外部原始 SpaCE 句对（需自备含 `context1`/`context2`/`judge` 的 JSON/JSONL）：`python -m evaluate.import_sentence_pairs <原始文件>.json --output results/evaluate/imported.jsonl`
- 补跑评测失败条目：`python -m evaluate.rerun --details results/evaluate/<模型>_step<N>_<时间戳>.details.jsonl --timeout-seconds 240`

### 可视化配置编辑器（`config_editor`）

`config_editor` 用本地浏览器编辑 `config_files/`，不修改现有提取/替换/标注流程。它需要可选的 NiceGUI 依赖：

```bash
uv sync --locked --extra editor --extra llm
python -m config_editor
```

- 默认同时展示**方位词**与**趋向动词**；`--corpus-type localization|direction` 只看一类，`--port 8765` 固定端口。
- 左侧按“语料类型 → `extract`/`annotate` → 文件”逐层展开。本期可编辑 `extract/split_rules.json5`、`extract/dependency_rules.json5`、`extract/role_lexeme.json5` 与类型根部的 `extractable.txt`；`annotate` 只展示、暂不支持编辑。
- 表单修改后点“保存”才写盘；保存前用现有加载器（`load_split_config`、`load_rule_set` + spaCy 编译、`load_role_lexeme`）校验，失败不会覆盖原文件。若文件被其他程序改过，保存会拒绝并提示重新加载；多标签页同时保存/删除同一文件时按文件加锁，只有一个成功。
- 保存期间继续修改表单/提示词会先暂存，保存结束后写回并保持“未保存”状态。默认模式浏览器打不开时会报错并停止服务；`--no-browser` 是显式例外。
- 源码预览默认只读；点“编辑源码/注释”可在预览中加入 `//`、`/* */` 注释。表单修改会规范化缩进/引号，但**已有注释与手工新增注释会保留**；保存仍以预览文本为准。读取时 CRLF 统一归一为 LF，保存时恢复原换行与 BOM。
- 删除文件前会备份到 `config_files/.config_editor_backups/`，并检测编辑期间的外部修改。缺失的 `direction/extract/split_rules.json5` 可直接新建。
- 编辑器只监听 `127.0.0.1`，启动时自动打开系统默认浏览器；Windows、Linux、macOS 桌面均可用。**没有图形浏览器的服务器环境不会启动**（无 `DISPLAY`/`WAYLAND_DISPLAY` 时明确报错）；自动化测试可加 `--no-browser` 后自行访问本地地址。
- `requirements.txt` 保持原流水线用途，不包含编辑器依赖；用 pip 安装时额外执行 `python -m pip install "nicegui>=3.17.1,<4"`。

### 填写角色词网配置

[`role_lexeme.json5` 编写指南](config_files/role_lexeme.md)提供完整模板、根词查询方法、修改前后的中文词例和排错步骤。词网术语见 [OMW 官方文档原文](https://omwn.org/docs.html)、[词性代码](https://omwn.org/doc/pos.html)和[上位关系](https://globalwordnet.github.io/gwadoc/#hypernym)。

`extract` 用[依存规则](config_files/dependency_rules.md)定位角色，再用词网检查角色中心词。以「桌子上的书」为例，`figure` 是「书」，`ground` 是「桌子」。[方位词配置](config_files/localization/role_lexeme.json5)默认检查这两个角色，[趋向动词配置](config_files/direction/role_lexeme.json5)默认只检查 `figure`；两者都关闭 `event` 动词检查。

1. **定义类别**：在 `concepts` 中写 `place: { omw: { roots: [{ lemma: "location", pos: "n" }] } }`。`place` 是自定义名称，`location` 是英文根词。该词性下的所有义项都会作为根，选词前要逐一核对释义。
2. **分配给角色**：例如在 `roles.ground` 里写 `any_of: ["physical", "place", "institution_place"]`，表示允许三个已定义类别中的任一个。角色的 `pos` 限定待查词的词性；任一义项自身或沿上位关系能到达允许的根即可通过。默认 `skip_upos` 跳过 `PROPN`、`PRON`；无义项时 `oov: "uncertain"` 标疑放行，改为 `"reject"` 则拒绝。有义项但没有命中根时始终拒绝。
3. **验证并重跑**：修改后将 `version` 加 1。运行 `python download_wn_models.py --language cmn --kind localization --check-only --offline` 检查词网、CILI 和根词，趋向动词改用 `--kind direction`。再按指南试查应收、应拒的词，确认后重新运行 `extract`；旧语料不会自动重判。

---

## 离线分析与常用工具

离线审查脚本**不调用 LLM、不修改输入文件**；`stanza_analysis` 与 `spacy_analysis`
会分别加载本地 Stanza / spaCy 句法模型并固定使用 CPU。更多参数见
[`analyze_tools/README.md`](analyze_tools/README.md)
（下例中的 `run_a.jsonl`、`run_b.jsonl`、`old.jsonl` 均为用户自备的本地输入，
`new.jsonl` / `new.csv` 为输出）：

```bash
# 导出逐词判定 / 句对 / annotate / evaluate CSV（均可加 --limit N 限制前 N 条记录）
python analyze_tools/extract/export_extract_verdicts_csv.py results/location_corpus.jsonl
python analyze_tools/replace/export_replace_pairs_csv.py results/location_pairs.jsonl --limit 100
python analyze_tools/annotate/export_annotate_results_csv.py run_a.jsonl --limit 100
python analyze_tools/evaluate/export_evaluate_details_csv.py model-a.details.jsonl --limit 100

# 对比两次运行结果（--output-dir 必须尚不存在）
python analyze_tools/extract/compare_extract_verdicts.py run_a.jsonl run_b.jsonl --output-dir analyze_results/extract_check
python analyze_tools/replace/compare_replace_pairs.py run_a.jsonl run_b.jsonl --output-dir analyze_results/replace_check
python analyze_tools/annotate/compare_annotate_results.py run_a.jsonl run_b.jsonl --output-dir analyze_results/annotate_check

# 下载句法模型：Stanza 默认当前语言到 stanza_models/，spaCy 默认 zh_core_web_sm 到 spacy_models/
# --language 也接受 zh-Hant / zh-TW 等 BCP 47 写法；显式指定时会在下载前校验模型语言
python download_stanza_models.py --language cmn
python download_spacy_models.py --language cmn

# Stanza 句法分析：分词 / 词性 / 依存句法，输出文本、CSV 与 SVG；模型目录取 config.STANZA_MODEL_DIR（默认 stanza_models/），输出 analyze_results/grammar_analysis/
# --download-model 现在委托根目录 download_stanza_models.py 的共享实现
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model
# 索引过期/损坏时显式刷新 resources.json（需配合 --download-model）
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model --refresh-resources --lang zh-hans
python analyze_tools/stanza_analysis/analyze_stanza.py --sentence "他从屋里走出来。"
python analyze_tools/stanza_analysis/analyze_stanza.py --input-file sentences.txt

# spaCy 句法分析：分词 / 词性 / lemma / 依存句法，输出文本、CSV 与 SVG；模型目录取 config.SPACY_MODEL_DIR（默认 spacy_models/），输出 analyze_results/spacy_analysis/
python analyze_tools/spacy_analysis/analyze_spacy.py --sentence "他从屋里走出来。"
python analyze_tools/spacy_analysis/analyze_spacy.py --input-file sentences.txt
# --download-model 委托根目录 download_spacy_models.py 的共享实现
python analyze_tools/spacy_analysis/analyze_spacy.py --download-model

# 其他实用工具：按词分层抽样 / 补筛 extract 错误条目 / 仅迁移 ID 与重排 CSV（保留原 schema_version，不补齐缺失证据）/ 查看 agent 列表
python -m extract.word_sampler --help
python -m extract.rescreen --help
python -m annotate.migrate_result_ids old.jsonl -o new.jsonl --csv-out new.csv
python -m annotate.spatial_agents --list
```

---

## 仓库结构

以下仅列出 Git 版本库中已跟踪的文件与目录（`LTP_model/`、`stanza_models/`、`spacy_models/`、`results/`、`log/`、`analyze_results/` 与 `model_config/api_keys.json` 需本地准备或运行时生成）：

```text
.
├── .python-version / pyproject.toml / requirements.txt / uv.lock   # Python 3.11 与依赖锁定
├── pipeline.py                                                     # 三阶段串联编排入口
├── download_stanza_models.py                                       # 下载当前 Stanza 模型到 stanza_models/
├── download_spacy_models.py                                        # 下载 spaCy 模型到 spacy_models/
├── download_wn_models.py                                           # 准备 OMW 词网到 wn_data/（固定版本、离线导入、来源清单）
├── pipeline_config/full.example.json5                              # pipeline --config 完整模板
├── model_config/api_keys.example.json                              # 模型配置与密钥模板
├── config_editor/                                                  # 浏览器配置编辑器（python -m config_editor，需 --extra editor）
│   ├── cli.py / repository.py / session.py                         # 轻量 CLI、文件仓库、编辑会话
│   ├── json5_document.py / validation.py / templates.py            # 注释保留、复用现有校验器、新建模板
│   └── ui/                                                         # NiceGUI 页面与 split/dependency/lexeme/prompt 表单
├── config.py / corpus_metadata.py                                  # 全局默认参数与语料类型元数据
├── agents.py / batch_inference.py / sync_cache.py / retry.py       # 模型调用、Batch 与同步缓存/重试
├── structured_schema.py / temperature_policy.py / pipeline_utils.py / file_paths.py / filter_funcs.py / agent_log.py / utils.py
│
├── extract/                        # 阶段 1：切句、句法分析、规则匹配、词网约束与初筛
├── replace/                        # 阶段 2：机械替换与双侧检查
├── annotate/                       # 阶段 3：特征、图式、同义判断与多模型投票
├── evaluate/                       # 独立评测：0–4 五档同义评测、导入与补跑
│
├── config_files/
│   ├── role_lexeme.md              # 角色词网配置编写说明与验证示例
│   ├── localization/               # 方位词词表、匹配/替换规则、分词修正表、特征/图式/判定表与示例
│   └── direction/                  # 趋向动词词表、匹配规则及当前空骨架配置
├── system_prompt/                  # 各阶段提示词模板（维护索引见 system_prompt/README.md）
├── analyze_tools/                  # extract / replace / annotate / evaluate 离线 CSV 导出与对比；stanza_analysis / spacy_analysis 句法分析
└── LOCAL_MODEL_SERVICE.md          # extract / replace 本地推理服务自动启停说明
```

---

## 常见坑点与延伸文档

1. **包入口与导入规范（旧脚本已删除）**：旧根目录转发脚本（`sentence_extract.py`、`sentence_replace.py`、`spatial_runner.py`、`all_in_one.py`、`word_sampler.py`、`migrate_result_ids.py` 等）已移除。请勿 `cd` 进子包目录运行或把子目录单独加入 `PYTHONPATH`；请统一在仓库根目录运行 `python -m extract`、`python -m replace`、`python -m annotate`、`python -m evaluate` 或 `python pipeline.py`，外部 Python 脚本应使用完整包路径导入（如 `from annotate import spatial_runner`）。
2. **调整分词切分配置须整批重跑**：新链路按语料类型读取各自配置目录下的 `split_rules.json5`（方位词 `config_files/localization/`、趋向动词 `config_files/direction/`）；某类目录没有该文件时跳过切分并继续执行。显式 `--split-config` 会覆盖本次运行的所有类型，指向不存在的路径仍会报错；混合两类且需要不同规则时请分两次运行。改变切分规则会引起 token 下标位移，旧数据不可增量续跑。旧 `--nlp-backend ltp` 链路仍使用 [`config.py`](config.py) 的 `LOCATIVE_SPLIT_*` 常量，与本表相互独立。
3. **语义口径与语言**：句法规则与词表目前仍以**汉语**为主。Stanza / spaCy 按 `--language` 选择句法模型和角色词元的词网；支持 ISO 639（1/2/3，如 `cmn`/`eng`/`jpn`、`zho`/`chi`）、BCP 47（`zh-Hans`、`zh-Hant`、`zh-CN`、`en-US`）和项目别名（`zh`/`en`/`ja`、`中文`/`英语`/`日本語` 等，见 [`language_check.py`](language_check.py) 的 `LANGUAGE_ALIASES`）。显式指定语言时，下载模型前会校验模型声明语言，不一致直接报错。中文默认简体，`zh-Hant`/`zh-TW`/`zh-HK` 会选用 Stanza 繁体模型；spaCy 的 `zh` 模型不区分简繁。[角色配置](#填写角色词网配置)里的根词始终用英文。旧 `--nlp-backend ltp` 链路按中文表面词查询，部分 LTP 词性会近似映射为 UPOS。新增语言时在 [`language_check.py`](language_check.py) 的 `LANGUAGE_PROFILES` 配置词网和模型，在 `LANGUAGE_ALIASES` 注册语言代码与别名，可另补冒烟词。
4. **提示词、Batch 续跑与本地服务范围**：
   - `annotate` 提示词按链路存放在 [`system_prompt/annotate/`](system_prompt/annotate/) 下的 `pair/`、`synonym/`、`all_in_one/` 及共享片段 `annotate_shared_feature_*.txt`；[`system_prompt/evaluate/`](system_prompt/evaluate/) 为历史留存模板，当前 `evaluate` 统一复用 `annotate` 提示词与查表资源。
   - `evaluate` 在原生 Batch 受理后出现失败/缺失项时不会自动改走同步重发，需用 `python -m evaluate.rerun` 补跑；`--batch-resume` 必须搭配显式 `--batch-cache`（`evaluate` 每次默认报告路径含新时间戳）。
   - `local_service` 自动启停仅挂在 `extract`、`replace` 与 `extract.rescreen`，在 `annotate`/`evaluate` 中使用本地模型前请自行启动服务。

**延伸文档：**
- 依存规则 `dependency_rules.json5` 字段与写法：[`config_files/dependency_rules.md`](config_files/dependency_rules.md)
- 角色词网配置 `role_lexeme.json5` 选根、填写与验证：[`config_files/role_lexeme.md`](config_files/role_lexeme.md)
- 本地模型服务生命周期管理：[`LOCAL_MODEL_SERVICE.md`](LOCAL_MODEL_SERVICE.md)
- 提示词模板索引与占位符规范：[`system_prompt/README.md`](system_prompt/README.md)
- 离线导出、对比与 Stanza / spaCy 句法分析手册：[`analyze_tools/README.md`](analyze_tools/README.md)
