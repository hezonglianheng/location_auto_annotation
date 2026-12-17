# 汉语空间语义语料构建与评测流水线

## 项目简介

这是一套面向汉语空间语言研究的语料工具：把原始文章加工成“原句—替换句”句对，再为句对标注空间特征、图式和同义关系，最后可以拿标注结果当参考来评测模型。当前内置两类研究对象——**方位词 `localization`** 与 **趋向动词 `direction`**，也支持在 `config_files/` 下创建其他语言或自定义配置目录。

工具链把 **Stanza / spaCy 句法分析**、**JSON5 规则树**、**Open Multilingual Wordnet 语义约束** 和 **LLM 结构化判断** 组合在一起。配置目录名就是配置标识，语言与业务规则由配置目录自己声明；本阶段优先保证中、英、日文单 token 原文保真，不实现短语范围、重新分词或全局反分词。旧 LTP 提取链路和 `*_expressions.json5` 规则已经移出主线，迁移说明留在 `instructions/archive/`。

这个仓库是**软件使用入口**：代码、配置模板和文档在这里，但词网、句法模型权重、本地模型配置 `model_config/models.json` 与 API 凭据不会凭空出现在本机，需要自行准备；其中 API 凭据绝不进入 Git，公开模型配置可按团队约定纳入版本控制。第一次来不用把所有文档读完，先跑通下面的[最小可运行示例](#最小可运行示例)找找手感，再按任务查[文档导航](#文档导航)。

> **当前配置提醒**：`direction` 目前有提取用的 `vocab.json5` 和 `dependency_rules.json5`，但 `alter_rules.json5` 的 `groups` 为空，`annotate/` 下的特征类别、图式表与判定表也还是待填写骨架，所以它不是开箱即用的完整链路。正式跑趋向动词前，请先检查并补齐 `config_files/direction/`（也可用 `config_editor` 可视化编辑）；运行任何语料类型前，都建议先看一眼对应配置目录的实际状态。

## 核心功能

| 模块 | 入口 | 一句话职责 |
| --- | --- | --- |
| 流水线编排 | `pipeline.py` | 固定按 `extract → replace → annotate` 执行，支持连续截取阶段、JSON5 配置、统一预检与覆盖保护 |
| 提取 | `python -m extract` | 切句、Stanza/spaCy 句法定位、规则与词网筛选、LLM 逐词初筛，产出带证据的原句 JSONL |
| 替换 | `python -m replace` | 按 `alter_rules.json5` 在单个词位做机械替换，并检查替换句的句法语义与空间义 |
| 标注 | `python -m annotate` | 准入合格句对、抽取空间特征、匹配图式、判断同义关系，支持单模型与多模型投票 |
| 评测 | `python -m evaluate` | 独立于三阶段流水线，以标注结果为参考运行 0–4 五档同义一致性评测，也支持导入外部句对与补跑 |
| 配置编辑器 | `python -m config_editor` | 在本地浏览器里编辑配置目录、规则树、示例与判定表，需额外安装 `editor` 依赖 |
| 离线分析与工具 | `analyze_tools/`、`utils/` | 导出/对比各阶段 CSV、Stanza/spaCy 句法分析（不调用 LLM），以及凭据管理、模型与词网下载等配套脚本 |

各模块内部字段、算法和详细参数放在 `instructions/` 下的专门手册里，本页只保留入口所需的信息。

## 流水线流程图

前三个阶段由 `pipeline.py` 串成一条接力线；`evaluate` 是独立评测入口，`analyze_tools` 是离线审查工具，两者都不会被 `pipeline.py` 自动调用：

```text
原始文章 JSONL（每行至少包含 {"content": "..."}）
   │
   ▼ 1. extract
   │    切句 → 词表初筛 → Stanza/spaCy 分析 → 规则 & 词网筛选 → LLM 逐词筛选
   │    产出：候选原句 JSONL（schema_version = "3.0"，保留逐候选证据）
   ▼ 2. replace
   │    读取 config_files/<类型>/alter_rules.json5 → 单位置机械替换 → LLM 双侧检查
   │    产出：候选句对 JSONL（pair_schema_version = "1.0"）
   ▼ 3. annotate
   │    准入合格句对 → 空间特征 → 图式匹配 → 同义判定 / 多模型投票
   │    产出：正式标注 JSONL（schema_version = "1.3"）+ CSV + Summary
   │
   ├──▶ evaluate（独立入口）
   │      以 annotate 结果为参考，对模型做 0–4 五档同义一致性评测；
   │      也支持通过 evaluate.import_sentence_pairs 导入外部句对 JSONL
   └──▶ analyze_tools（离线审查）
          导出/对比 extract、replace、annotate、evaluate 结果；
          stanza_analysis / spacy_analysis 加载本地句法模型做分析，不调用 LLM、不修改输入
```

所有阶段都通过 `--corpus-type` 选择 `config_files/<目录名>/` 下的配置（默认 `localization`，内置另有 `direction`；未知或缺失目录会直接报错，不会悄悄回退）。目录名就是配置标识，别名只做过渡映射；规则、提示词、示例和判定表都跟着配置目录走。`pipeline.py` 的完整接口见[流水线手册](instructions/pipeline/README.md)。

## 快速安装

- **环境要求**：Python `>=3.11,<3.12`（见 `.python-version`），支持 Linux x86_64/aarch64、Windows x86_64、macOS arm64。
- **始终在仓库根目录执行**：项目没有打包成系统命令（`pyproject.toml` 中 `package = false`），也不要把子目录单独塞进 `PYTHONPATH` 或 `cd` 进子模块运行。
- **推荐用 uv 安装**：

```bash
uv sync --locked --extra llm
```

`uv sync` 会创建 `.venv`，但不会自动激活终端。之后二选一：

- 不激活，直接在命令前加 `uv run --extra llm`，例如 `uv run --extra llm python pipeline.py --help`；
- 先激活环境再直接用 `python`：Linux/macOS 执行 `source .venv/bin/activate`，Windows PowerShell 执行 `.\.venv\Scripts\Activate.ps1`。

需要浏览器配置编辑器时再加 `--extra editor`，例如 `uv sync --locked --extra llm --extra editor`。也可以用 `python -m venv .venv` 创建虚拟环境后执行 `python -m pip install -r requirements.txt`（编辑器另需 `python -m pip install "nicegui>=3.17.1,<4"`）。

安装完依赖只是把“外壳”准备好，真正跑模型前还要在本机准备三类资源（它们都不在 Git 里）：

1. **词网资源**：`extract` 的词网语义检查需要 Open Multilingual Wordnet 数据，可先运行 `python -m utils.download.download_wn_models`（按语言准备，默认中文；详见[模型与词网下载手册](instructions/utils/download/README.md)）。
2. **句法模型**：Stanza / spaCy 模型会在首次需要时自动下载到 `stanza_models/`、`spacy_models/`，也可提前用 `utils.download` 下的对应脚本准备。
3. **LLM 模型与凭据**：若 `model_config/models.json` 尚不存在，从 `model_config/models.example.json` 复制一份（已有配置时请直接检查并修改，避免覆盖），填写服务信息和**凭据名**（不要写明文 `api_key`）；密钥通过 `python credentials_manage set <凭据名>` 存入系统 Keyring，无桌面环境可用环境变量。命令里的 `my-model` 是这里的模型配置键，不是服务商型号。详见[凭据管理](instructions/credentials_manage/README.md)与[本地模型服务](instructions/model_config/LOCAL_MODEL_SERVICE.md)。

## 最小可运行示例

### 先来个零密钥热身：把样例句对转成 evaluate 能读的 JSONL

仓库自带 `config_files/sample_sentence_pairs.json`，里面是原始 SpaCE 风格的句对数组（字段有 `context1`、`context2`、`judge`、`reason` 等）。`evaluate` 只扫描 JSONL，参考标签读取 `judgement.same_meaning`、句子读取 `pair.a.sentence` / `pair.b.sentence`，所以直接把原始 JSON 数组丢给 `evaluate --corpus` 会得到 0 条可评测样本。先做一次显式转换：

```bash
python -m evaluate.import_sentence_pairs config_files/sample_sentence_pairs.json \
  --output results/evaluate/sample_sentence_pairs.jsonl
```

预期会看到类似输出：

```text
已转换 1592 条 → results/evaluate/sample_sentence_pairs.jsonl
```

这里的 1592 是当前样例里的句对总数（其中 `judge: true` 860 条、`judge: false` 732 条）。输出文件每行一条 JSON，包含：唯一的 `id`（原始 `qid` 有重复时也会补序号，避免被评测入口按 id 去重）、`pair.a/b.sentence`、映射成严格布尔值的 `judgement.same_meaning`（原始 `reason` 有内容时一并保留），以及原样留作审计的 `reference_meta`（`source`、`qid`、提示词、模板等来源字段）。这一步只是本地格式转换，不联网、不调模型、不需要密钥；它也不等于已经完成标注或评测。重复运行前请换输出路径，或确认后加 `--overwrite`（输入文件永远不能当输出）。准备好模型和凭据后，就可以把这个 JSONL 交给 `evaluate`，细节见[评测手册](instructions/evaluate/README.md)。

### 再预检一下三阶段命令（`--dry-run`，只打印不执行）

准备一个原始文章文件，例如新建 `data/raw.jsonl`，每行至少包含 `content` 字段：

```json
{"content": "小猫正安静地趴在桌子下面，桌子上放着一本书。"}
```

然后从仓库根目录做一次预检：

```bash
python pipeline.py \
  --source data/raw.jsonl \
  --corpus-type localization \
  --extract-model my-model \
  --replace-model my-model \
  --annotate-args '["--model", "my-model", "--limit", "10", "--batch", "off"]' \
  --dry-run
```

预期终端会依次打印 `[extract] ...`、`[replace] ...`、`[annotate] ...` 三行完整的子阶段命令，退出码为 0。`--dry-run` 只做参数、路径、输入存在性、覆盖冲突和输入输出同文件等预检，**不会执行任何阶段、不会创建输出目录、不会调用模型，也不会检查模型配置键是否存在、凭据是否可用、词网/句法模型是否下载完毕**。这里的 `my-model` 是占位符，正式运行前要换成你在 `model_config/models.json` 里配置好的模型键。去掉 `--dry-run` 才会真正运行；以 `localization` 为例，默认产物是 `results/location_corpus.jsonl`、`results/location_pairs.jsonl` 和 `results/location_annotated.jsonl`（同时生成 CSV 与 summary）。想少写引号、少踩 Shell 转义坑，可以复制 `pipeline_config/full.example.json5` 改路径和模型后用 `--config`，详见[流水线手册](instructions/pipeline/README.md)。

> 上面是 Bash 折行写法；Windows PowerShell 可合并为单行（PowerShell 5.1 中 JSON 数组里的双引号需用 `\"` 转义），或直接改用 JSON5 配置文件。

## 文档导航

按你手头的任务找入口，不必从头读到尾：

### 想跑通或改造完整流水线

- **[流水线手册](instructions/pipeline/README.md)**：`pipeline.py` 的阶段截取、路径规则、`--*-args` 透传、JSON5 配置、覆盖保护、失败处理与排错。
- [extract：提取候选句](instructions/extract/README.md)：切句、句法规则、词网检查、LLM 初筛和 v3 原句结构。
- [replace：生成候选句对](instructions/replace/README.md)：`alter_rules.json5` 替换、双侧检查、抽样模式与句对契约。
- [annotate：空间标注](instructions/annotate/README.md)：特征、图式、同义判断、多模型投票和输出文件规划。
- [evaluate：独立评测与导入](instructions/evaluate/README.md)：0–4 五档评测、指标报告、外部句对导入与失败补跑。

### 想改配置、规则或提示词

- [配置文件与目录总览](instructions/config_files/README.md)：配置目录结构、各文件职责、语言与校验规则。
- [依存规则编写指南](instructions/config_files/dependency_rules.md)：`dependency_rules.json5` 的字段、写法和排错。
- [角色词网配置指南](instructions/config_files/role_lexeme.md)：`role_lexeme.json5` 如何选英文根词、分配角色并验证。
- [可视化配置编辑器](instructions/config_editor/README.md)：用本地浏览器编辑配置目录、JSON5/CSV 文档和新建配置。
- [提示词模板与占位符](instructions/system_prompt/README.md)：`system_prompt/` 的目录约定、模板索引与维护方式。

### 想接模型、管密钥或准备本地资源

- [凭据管理](instructions/credentials_manage/README.md)：Keyring/环境变量、`set/list/show/check/export/import`、迁移与文件安全。
- [本地模型服务](instructions/model_config/LOCAL_MODEL_SERVICE.md)：`local_service` 的启动/停止范围与本地服务配置。
- [模型与词网下载](instructions/utils/download/README.md)：WordNet、Stanza、spaCy 资源的下载、离线导入与目录覆盖。

### 想离线审查结果或做句法分析

- [analyze_tools 总览](instructions/analyze_tools/README.md)：不调 LLM 的离线工具入口与通用约定。
- 分模块工具：[extract 导出/对比](instructions/analyze_tools/extract/README.md)、[replace 导出/对比](instructions/analyze_tools/replace/README.md)、[annotate 导出/对比](instructions/analyze_tools/annotate/README.md)、[evaluate 明细导出](instructions/analyze_tools/evaluate/README.md)。
- 句法分析：[Stanza 分析](instructions/analyze_tools/stanza_analysis/README.md)、[spaCy 分析](instructions/analyze_tools/spacy_analysis/README.md)。

### 想了解旧流程如何迁移

- [阶段迁移说明（历史归档）](instructions/archive/stage-migration.md)：旧入口、旧配置与历史结果的迁移记录与注意事项；仅作历史参考，不是现行操作指南。

## 项目许可与引用信息

当前仓库**未配置开源许可证，也没有提供标准引用信息**：根目录及项目配置中未找到 `LICENSE` / `LICENSE.md`、`CITATION.cff`，`pyproject.toml` 也没有声明 `license` 字段。在使用、复制分发、二次开发、商用或基于本项目发表成果之前，请先联系仓库维护者确认授权范围、署名方式与引用要求，不要默认把它当作可自由再分发的项目。

另外，仓库内的样例句对、外部词网、Stanza / spaCy 模型及其下载脚本涉及的第三方资源，各有自己的来源与使用条款；引用或再分发这些内容时，请单独核对原始来源的许可与引用方式。
