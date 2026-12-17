# 资源与模型下载工具（`utils.download`）

[返回项目说明](../../../README.md) · [文档导航](../../../README.md#文档导航)

这个目录负责把三类“没有随 Git 分发”的资源准备好：

| 资源 | 入口 | 默认位置 | 主要用途 |
| --- | --- | --- | --- |
| Open Multilingual Wordnet（OMW）词网 + CILI 索引 | `python -m utils.download.download_wn_models` | `wn_data/` | `extract` 的角色词元语义闸门、根概念校验 |
| Stanza 句法模型 | `python -m utils.download.download_stanza_models` | `stanza_models/` | `extract` 及 `analyze_tools/stanza_analysis` 的分词/词性/依存分析 |
| spaCy 句法模型 | `python -m utils.download.download_spacy_models` | `spacy_models/` | `extract`（`--nlp-backend spacy`）及 `analyze_tools/spacy_analysis` |

三个脚本都可以在仓库根目录直接用 `python -m utils.download.<脚本>` 运行（也兼容直接跑脚本文件，但推荐模块入口）。`extract` 首次真正需要资源时会按需自动下载句法模型和词网；不过为了可复现、离线部署和提前发现网络问题，建议先显式运行对应脚本把资源准备好。

下文命令均从**仓库根目录**执行，并假设已激活项目虚拟环境（`uv sync --locked --extra llm` 或 `pip install -r requirements.txt`，详见根 [`README.md`](../../../README.md#快速安装)）。

---

## 1. Open Multilingual Wordnet 词网

### 1.1 它下载什么、放在哪里

词网资源计划由 `extract.lexeme_check.wordnet_resources` 统一编排，版本全部固定，**不使用 `latest`**：

| `--language` | 资源计划（自动去重） |
| --- | --- |
| 默认 / 中文（`cmn`、`zh`、`中文` 等） | `omw-cmn:2.0` + `omw-en:2.0` + `cili:1.0` |
| 英语（`eng`、`en` 等） | `omw-en:2.0` + `cili:1.0` |
| 日语（`jpn`、`ja` 等） | `omw-ja:2.0` + `omw-en:2.0` + `cili:1.0` |

- 英文锚定词网 `omw-en:2.0` 总是随非英语词网一起加载，用于解析英文根概念和沿上位关系扩展；CILI 是跨语言概念索引，固定为 `cili:1.0`。
- `--no-cili` 可从计划中移除 CILI（一般不需要；改动 `role_lexeme.json5` 做校验时建议保留默认计划）。
- `--language` 支持 ISO 639 1/2/3、BCP 47 和项目别名（如 `cmn`/`zho`/`chi`、`zh-Hans`、`zh-Hant`、`eng`/`en`、`jpn`/`ja`、`中文`、`英语`、`日本語` 等，完整别名表见 [`utils/corpus/language_check.py`](../../../utils/corpus/language_check.py) 的 `LANGUAGE_ALIASES`）；当前项目支持的语言为 `cmn`、`eng`、`jpn`，其他语言会在联网/建目录前报错退出。
- 数据目录优先级：`--data-dir PATH` > 环境变量 `WN_DATA_DIR` > 默认 `wn_data/`（`config.WORDNET_DATA_DIR`）。运行 `extract` 时使用的也是这套目录解析，所以下载和运行要使用同一个 `WN_DATA_DIR` / `--data-dir`。

数据目录里会有：

```text
wn_data/
├── wn.db                 # wn 客户端导入后的 SQLite 词网数据库
├── downloads/            # wn 缓存的原始归档（同时是各子词网 LICENSE 的载体）
├── resources.json        # 来源清单
└── .wn-download.lock     # 跨进程下载/导入锁（运行后出现，可忽略）
```

- `downloads/` 里的缓存文件名通常是 URL 哈希、**没有扩展名**；对照 `resources.json` 里各资源的 `cache` 字段可以确认哪个文件对应哪个 spec。资源来自 `wn.download`，脚本不在额外位置保留副本。
- `resources.json` 记录：spec、候选 URL、缓存路径与实际 SHA-256、实际导入的本地归档路径与 SHA-256、导入时间、`wn` 版本、说明等，便于复核版本与来源。它由脚本原子写入；`--check-only` 不写它。

### 1.2 参数速查（以 `--help` 和源码为准）

```text
python -m utils.download.download_wn_models [-h]
    [--language LANGUAGE] [--kind KIND] [--data-dir DATA_DIR]
    [--bundle] [--archive PATH] [--offline] [--check-only]
    [--no-cili] [--retries RETRIES]
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--language` | `cmn` | 语料语言；支持 ISO 639-3（`cmn`/`eng`/`jpn`）、ISO 639-1/2、BCP 47 及项目别名。 |
| `--kind` | `localization` | 读取哪个配置目录下的 `role_lexeme.json5` 来校验根概念（目录名或旧别名，如 `direction` / `趋向动词`）。未知或缺失配置目录会在创建目录、联网、写文件之前报错退出。 |
| `--data-dir` | 环境变量 `WN_DATA_DIR` 或 `wn_data/` | 词网数据目录；支持 `~` 展开。 |
| `--bundle` | 关 | 额外下载整包 OMW（`omw:2.0`，含多种语言）并导入；它只是分发方式，成员是否齐全仍按目标语言计划校验。 |
| `--archive PATH` | 无 | 导入本地归档（可重复传多个；支持 `.tar.xz`、`.xml`、`cili.tsv.xz` 等 `wn.add` 接受的格式）。**只加 `--archive` 而不加 `--offline` 时仍会联网补齐计划里缺少的资源**；要保证不联网必须显式加 `--offline`。 |
| `--offline` | 关 | 严格离线：绝不联网，缺少资源时报错退出（退出码 2）。 |
| `--check-only` | 关 | 只报告资源状态并跑语义探针；不下载、不导入、不建库/建目录、不写来源清单。`--offline` 可一起写以强调不联网。 |
| `--no-cili` | 关 | 资源计划不含 `cili:1.0`。 |
| `--retries N` | `2` | 单个资源下载遇到可恢复网络错误后的重试次数（总尝试 `N+1` 次）；对 `404`、坏包等不重试。 |

退出码：`0` 成功；`2` 参数/语言/配置目录错误、资源缺失、下载/导入/文件系统失败、或语义探针未通过。脚本不做字节级断点续传：`wn` 只复用完整缓存并重下失败文件，脚本对可恢复网络错误做有限次退避重试。

### 1.3 常用命令

```bash
# 默认：中文词网 + 英文锚定 + CILI
python -m utils.download.download_wn_models

# 英语 / 日语
python -m utils.download.download_wn_models --language eng
python -m utils.download.download_wn_models --language jpn

# 额外取回整包 OMW（omw:2.0）
python -m utils.download.download_wn_models --bundle

# 只检查现有资源与语义探针，不联网、不写入（建议用于离线环境验收）
python -m utils.download.download_wn_models --language cmn --check-only --offline

# 改完 role_lexeme.json5 后按对应配置目录检查词网、CILI 与根概念
python -m utils.download.download_wn_models --language cmn --kind localization --check-only --offline
python -m utils.download.download_wn_models --language cmn --kind direction --check-only --offline
```

脚本最后会跑一条「冒烟词 → ILI → 英文锚定 → 上位链」的语义探针来验证数据真的可用，而不仅是“文件存在”：

- 根概念来自 `config_files/<kind>/extract/role_lexeme.json5`（`--kind` 决定），打印解析出的根概念 ILI 数量；探针本身不受角色开关影响。
- 已登记的冒烟词：`cmn` 用 `学校`，`eng` 用 `school`，`jpn` 用 `犬`；未登记冒烟词的语言跳过探针。
- 任一冒烟词失败即以退出码 `2` 结束。修改角色词网配置后记得把 `version` 加 1，并参考 [`../../config_files/role_lexeme.md`](../../config_files/role_lexeme.md)。

### 1.4 无外网服务器的离线导入

思路：在**有网机器**上跑一次下载（例如 `python -m utils.download.download_wn_models --language cmn`），然后选一种方式把归档带到目标机器：

1. **直接拷 `wn_data/downloads/` 整个目录**（最省事）：文件名是 URL 哈希、没有扩展名，照原样拷到目标机器任意目录（例如 `D:/wn_archives/`）。对照 `resources.json` 中每个资源的 `cache` 字段确认每个 spec 对应哪个文件。
2. 或者只拷你需要的原始归档（如 `omw-cmn-2.0.tar.xz`、`omw-en-2.0.tar.xz`、`cili.tsv.xz`）。

然后在**无外网机器**上用 `--offline --archive` 导入：

```bash
# 示例：导入原始命名的归档到 D:/wn 数据目录（路径换成你的实际位置）
python -m utils.download.download_wn_models --language cmn --offline \
  --data-dir D:/wn \
  --archive D:/wn_archives/omw-cmn-2.0.tar.xz \
  --archive D:/wn_archives/omw-en-2.0.tar.xz \
  --archive D:/wn_archives/cili.tsv.xz

# 若拷过去的是 downloads/ 里的哈希文件名，直接把那些文件路径传给 --archive 即可
python -m utils.download.download_wn_models --language cmn --offline \
  --data-dir D:/wn \
  --archive D:/wn_downloads/<omw-cmn 缓存文件名> \
  --archive D:/wn_downloads/<omw-en 缓存文件名> \
  --archive D:/wn_downloads/<cili 缓存文件名>

# 导入后验收（不联网、不写文件）
python -m utils.download.download_wn_models --language cmn --offline --check-only --data-dir D:/wn
```

要点：

- `wn.add` 对已导入的 lexicon 自动跳过，所以重复执行 `--archive` 是幂等的。
- 整包归档（`omw:2.0`）只在联网端用过 `--bundle` 才会缓存；直接拷文件导入成员时不必加 `--bundle`，成员按目标语言计划校验。
- 建议最后加 `--offline --check-only` 显式验收，确保目标机器确实不依赖网络即可运行；该模式不建库、不写 `resources.json`。
- `resources.json` 会记录实际导入的归档路径与 SHA-256（`import_source` / `archives` / `sources`），和候选 URL 分开，方便追溯离线文件来源。

### 1.5 与 `extract` 自动准备的关系

- `extract` 首次需要词网时，`WordNetGate` 默认 `allow_download=True`：缺目标语言词网与英文锚定语料会自动下载补齐；CILI 建议仍用本脚本预先安装（脚本默认计划包含它）。要严格离线时，请先运行本脚本准备资源并通过 `--check-only --offline`，或在代码/调用点传 `allow_download=False`。
- 语义闸门默认从 `WN_DATA_DIR` / `wn_data/` 加载；运行 `extract` 时使用了自定义目录的话，记得环境变量或 `--data-dir` 保持一致。

---

## 2. Stanza / spaCy 句法模型

### 2.1 共同点

- 两个下载脚本都委托 [`syntax_backend/model_downloads.py`](../../../syntax_backend/model_downloads.py) 的共享实现；`extract` 首次真正加载模型时也调用同一实现（`ensure_stanza_models` / `ensure_spacy_model`），所以手动下载和运行时自动下载的行为一致。
- 模型目录优先级：命令行 `--model-dir` > 环境变量 `STANZA_MODEL_DIR` / `SPACY_MODEL_DIR` > 默认 `stanza_models/` / `spacy_models/`（均在仓库根目录，已在 `.gitignore` 中忽略）。运行 `extract` 或离线分析时使用同一套 `config` 目录设置。
- 支持的语言同样来自 `LANGUAGE_PROFILES`：`cmn`（中文，Stanza 默认 `zh-hans`；`zh-Hant`/`zh-TW`/`zh-HK` 选择 `zh-hant`）、`eng`（英文）、`jpn`（日文）。`--language` 接受 ISO 639-1/2/3、BCP 47 与项目别名；spaCy 的 `zh` 模型不区分简繁。
- **显式指定 `--language`（或 Stanza 的 `--lang`）时，下载前会校验模型声明语言，不一致直接报错，不会先下载权重。** spaCy 在官方模型元数据网络不可达时会打印警告继续下载，但发布到 `spacy_models/<模型>/` 前仍会用解压出的 `config.cfg` / `meta.json` 强校验，校验失败不会写入模型目录；官方 meta 损坏或缺字段则下载前直接失败。
- 两个下载都带跨进程文件锁（`.stanza-download.lock` / `.spacy-download.lock`）并采用临时目录写完再发布的策略，避免半截模型目录；模型已齐全时默认直接复用。
- 出错（语言不匹配、网络失败、依赖缺失、wheel 损坏等）统一打印中文错误并以退出码 `2` 结束。

### 2.2 Stanza 模型：`download_stanza_models`

```text
python -m utils.download.download_stanza_models [-h]
    [--lang LANG] [--language LANGUAGE] [--model-dir MODEL_DIR]
    [--package PACKAGE] [--refresh-resources]
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--language` | 无 | 语料语言（ISO 639-1/2/3、BCP 47、项目别名，如 `cmn`、`zho`、`chi`、`zh-Hant`、`en`、`ja`）。据此确定 Stanza 语言并启用下载前语言校验；与 `--lang` 同时给出时必须一致，不一致直接报错。 |
| `--lang` | 无 | Stanza 语言代码（如 `zh-hans`、`ja`）；给出时也启用下载前语言校验。省略时取 `--language` 推导的语言；两者都省略时取 `config.STANZA_LANG`（默认 `zh-hans`，此时不启用显式语言校验）。 |
| `--model-dir` | `config.STANZA_MODEL_DIR` | 模型存放目录，默认 `stanza_models/`（或环境变量 `STANZA_MODEL_DIR`）。 |
| `--package` | `config.STANZA_PACKAGE`（`default`） | Stanza package 名称。 |
| `--refresh-resources` | 关 | 下载前先刷新模型目录共享的 `resources.json`，再按刷新后的清单校验/补齐。它是本脚本的参数（`analyze_stanza.py --download-model` 也有），**不是 `extract` 参数**。 |

行为要点：

- 只下载 `extract` 新链路实际使用的处理器：`tokenize`、`pos`、`lemma`、`depparse`（`STANZA_PROCESSORS`），不是整语言默认大礼包。
- 就绪检查要求 `resources.json` 存在且该语言/package/处理器对应的 `.pt` 文件存在且非空；齐全时直接返回，不重复下载，也不创建锁文件。清单已在本地时检查完全只读；清单缺失且显式指定语言时，会先获取 `resources.json`（这一步早于任何权重下载）再校验，语言校验不通过或模型不齐时才进入加锁下载流程。
- 下载失败且提示无法访问 `huggingface.co` 时，可以按错误提示先设置镜像再重试：

  ```bash
  export HF_ENDPOINT=https://hf-mirror.com
  python -m utils.download.download_stanza_models --language cmn
  ```

常用命令：

```bash
# 默认当前配置语言 zh-hans
python -m utils.download.download_stanza_models

# 按语料语言准备
python -m utils.download.download_stanza_models --language cmn
python -m utils.download.download_stanza_models --language eng
python -m utils.download.download_stanza_models --language jpn

# 繁体中文（映射到 Stanza 的 zh-hant）
python -m utils.download.download_stanza_models --language zh-Hant

# 清单过期/损坏时先刷新再补模型
python -m utils.download.download_stanza_models --language cmn --refresh-resources

# 自定义模型目录
python -m utils.download.download_stanza_models --language cmn --model-dir D:/models/stanza
```

### 2.3 spaCy 模型：`download_spacy_models`

```text
python -m utils.download.download_spacy_models [-h]
    [--model MODEL] [--language LANGUAGE] [--model-dir MODEL_DIR]
    [--version VERSION] [--wheel WHEEL] [--force]
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--model` | 按 `--language` 或 `config.SPACY_MODEL` 推断（默认 `zh_core_web_sm`） | spaCy 模型名；也可以传一个本地模型目录（需含完整 `config.cfg`/`meta.json`）。 |
| `--language` | 无 | 语料语言（ISO 639-3/BCP 47/别名，如 `cmn`、`zh-Hant`、`en`、`ja`）。用于选择默认模型（中文 `zh_core_web_sm`、英文 `en_core_web_sm`、日文 `ja_core_news_sm`，均以 `LANGUAGE_PROFILES` 为准）并在下载前校验模型声明语言。 |
| `--model-dir` | `config.SPACY_MODEL_DIR` | 模型存放根目录，默认 `spacy_models/`（或环境变量 `SPACY_MODEL_DIR`）；最终模型在其下 `<模型名>/`。 |
| `--version` | 无 | 模型版本；省略时按当前 spaCy 版本查询官方兼容表自动选择。指定后跳过兼容表查询，直接按该版本下载。 |
| `--wheel` | 无 | 本地模型 wheel 路径（离线安装用）：跳过版本查询和联网下载，但会校验 wheel 内模型结构与语言声明。 |
| `--force` | 关 | 即使目标目录已有完整模型也重新下载/替换（也会跳过硬已安装 Python 包的复用）。 |

行为要点：

- 脚本把官方模型 wheel 里的模型数据目录解压到 `spacy_models/<模型名>/`，再交给 `spacy.load(目录)` 使用；**不会把模型安装进当前 Python 环境**，也不改写虚拟环境。
- 目标目录已有完整模型（`config.cfg` 与 `meta.json` 存在）时直接复用；若同名模型已经作为 Python 包安装，且未指定 `wheel`/`force`，也会从已安装包里复制数据目录过来。
- 下载后、发布前会检查 `meta.json` 里的 `requirements`，缺少依赖会报错提示先 `uv sync --locked`（或安装对应包）。
- 官方兼容表/模型下载网络失败会有限次重试后报错；离线环境优先使用 `--wheel`。
- 发布前还会用解压出的 `config.cfg`/`meta.json` 强校验模型语言，校验失败不会写入目标目录。

常用命令：

```bash
# 默认 zh_core_web_sm
python -m utils.download.download_spacy_models

# 按语料语言准备
python -m utils.download.download_spacy_models --language cmn
python -m utils.download.download_spacy_models --language eng
python -m utils.download.download_spacy_models --language jpn

# 显式指定模型/版本/目录
python -m utils.download.download_spacy_models --model zh_core_web_sm --model-dir D:/models/spacy
python -m utils.download.download_spacy_models --language cmn --version 3.8.0

# 离线安装本地 wheel（跳过联网）
python -m utils.download.download_spacy_models --language cmn --wheel D:/wheels/zh_core_web_sm-3.8.0-py3-none-any.whl

# 强制重下/替换已有模型
python -m utils.download.download_spacy_models --language cmn --force
```

离线准备 Stanza / spaCy 的额外提示：

- **spaCy**：在有网机器下载同版本 wheel（或直接拷完整 `spacy_models/<模型名>/` 目录到目标机器相同目录），目标机器用 `--wheel` 或直接复用目录；目录布局要求 `<模型名>/config.cfg`、`<模型名>/meta.json`。
- **Stanza**：在有网机器用本脚本下载完整 `stanza_models/`（含 `resources.json` 与语言子目录下的 `.pt` 文件），整目录拷到目标机器；再通过 `STANZA_MODEL_DIR` 或 `--model-dir` 指向它。本地就绪检查不联网，只要文件齐全即可复用。
- **OMW**：使用上一节的 `--offline --archive` 流程。

---

## 3. 离线分析与按需准备模型的关系

- `extract` 首次真正需要句法模型时会按需自动调用共享实现：缺 Stanza 模型就 `ensure_stanza_models(...)`，缺 spaCy 模型就 `ensure_spacy_model(...)`，下载到 `stanza_models/` / `spacy_models/`（或环境变量指定的目录）。不跑 `extract` 时，显式运行下载脚本可以提前完成准备并校验语言。
- 离线分析工具：`analyze_tools/stanza_analysis/analyze_stanza.py` 与 `analyze_tools/spacy_analysis/analyze_spacy.py` 加载本地模型并固定使用 CPU 做分析；它们的 `--download-model` 分别委托 `download_stanza_models` / `download_spacy_models` 的共享实现。`analyze_stanza.py` 的 `--refresh-resources` 需配合 `--download-model` 使用。详见 [`../../analyze_tools/README.md`](../../analyze_tools/README.md)。
- 只做离线导出/对比、不调用句法分析或 LLM 的工具（如 `analyze_tools/extract/...` 的 CSV 导出与对比脚本）通常不需要这些模型；以各工具帮助为准。
- 想让运行时和下载使用同一资源目录，请在同一个 shell / 服务环境里设置 `WN_DATA_DIR`、`STANZA_MODEL_DIR`、`SPACY_MODEL_DIR`；命令行 `--data-dir` / `--model-dir` 只影响当次下载脚本，不会持久化。

相关文档：[`../../extract/README.md`](../../extract/README.md)（`extract` 如何使用句法与词网）、[`../../analyze_tools/README.md`](../../analyze_tools/README.md)（离线句法分析）、[`../../config_files/role_lexeme.md`](../../config_files/role_lexeme.md)（角色词网配置与校验）。

---

## 4. 常见排错

| 现象 | 可能原因与处理 |
| --- | --- |
| `不支持的语言 ...` / `语言 ... 不在项目支持范围内` | 检查拼写；当前支持 `cmn`/`eng`/`jpn` 及别名表里的写法（如 `zh-Hans`、`zh-Hant`、`zh-TW`、`zh-CN`、`en-US`、`中文`、`英语`、`日本語`）。下载和 `extract` 都会在联网前校验。 |
| `缺少词网资源` / 离线模式报错 | 当前数据目录里缺少计划内资源。确认 `--data-dir` 与 `WN_DATA_DIR` 指向同一目录；联网补齐，或按“离线导入”用 `--offline --archive` 传入全部归档（包括 CILI）。只加 `--archive` 不加 `--offline` 仍会联网。 |
| `只有 N 个 active ILI，未达到 cili:1.0 完整性下限` / `仍有 N 个 ILI 未收录` | CILI 没有完整导入（或只导入了残缺包）。重新准备 `cili:1.0` 归档/资源，确保 active ILI 达标且 `presupposed` 为 0；可再用 `--check-only --offline` 验收。 |
| `冒烟词 ... 未通过语义探针`（退出码 2） | 词网库不完整、语言/词网不匹配、`--kind` 指向的配置根概念不在英文锚定词网中，或数据损坏。先看探针输出的 `reason`；用 `--kind` 确认配置目录，用 `--check-only` 看每个 spec 状态，必要时重建数据目录后重新导入。 |
| `无法导入 wn ... 请先安装依赖` | 虚拟环境缺少 `wn`；在仓库根目录重新同步依赖（`uv sync --locked --extra llm` 或安装 `wn>=1.1,<2`）。 |
| `词网数据库 ... 里有 N 个词网，但当前 wn 读取不到` / 数据库损坏 | `wn` 版本与数据库结构不兼容，或 `wn.db` 损坏。对齐项目依赖版本，或换一个新的 `--data-dir` 重新下载/导入。 |
| `--check-only` 没有下载资源 | 设计如此：`--check-only` 只检查并跑探针，不下载、不导入、不建目录、不写清单；先去掉 `--check-only` 执行下载或 `--offline --archive` 导入。 |
| `--kind` 报错/配置目录不存在 | `--kind` 必须是 `config_files/<目录名>` 下真实存在且带合法配置的目录名或旧别名（默认 `localization`，趋向动词用 `direction`/`趋向动词`）。它只影响根概念与 `role_lexeme.json5` 读取，不决定下载哪种语言；语言用 `--language`。 |
| Stanza 下载失败并提示无法访问 `huggingface.co` | 先设置镜像 `HF_ENDPOINT=https://hf-mirror.com` 再重试；或把有网机器上的完整 `stanza_models/` 拷到目标机器，并用 `STANZA_MODEL_DIR` 或 `--model-dir` 指向它。 |
| Stanza 清单过旧/损坏/语言校验与预期不符 | 用 `--refresh-resources` 先刷新 `resources.json` 再校验和下载；注意它是下载脚本（以及 `analyze_stanza.py --download-model`）的参数，不是 `extract` 的参数。 |
| Stanza 报错 `--language ... 与 --lang ... 指向不同语言` | 两个参数同时给了但映射结果不一致；只留一个，或让二者指向同一语言（如 `--language cmn --lang zh-hans`）。 |
| Stanza 下载很慢或中断 | 模型较大且下载有限次重试；检查网络/代理与磁盘空间，重跑会复用已完整缓存并补齐缺失项。 |
| spaCy 报“模型声明语言与请求不一致” | `--language` 与 `--model` 配错（例如用 `--language eng` 配中文模型）。`zh-Hant` 仍会选 `zh_core_web_sm`（spaCy 中文模型不区分简繁）；改用匹配的模型/语言。 |
| spaCy 报无法获取官方兼容表 / 没有兼容模型 | 当前网络访问不到兼容表，或当前 spaCy 版本没有该模型；指定 `--version` 重试，或离线用 `--wheel` 提供匹配版本的模型 wheel。 |
| spaCy `--wheel` 报找不到 `config.cfg` / 缺 `config.cfg`、`meta.json` | 本地 wheel 结构不对或与 `--model` 名称不匹配；确保 wheel 是官方对应模型、内部有 `<模型名>/<版本>/config.cfg`，并让 `--model` 与模型名一致。 |
| spaCy 报缺少依赖 | 模型的 `meta.json` 要求额外包；先在项目环境执行 `uv sync --locked` 或安装对应依赖后重跑。 |
| 运行时找不到已下载的模型 | 下载时用了 `--model-dir` / `--data-dir` 或环境变量，但运行时没带同样的目录设置。统一用 `STANZA_MODEL_DIR` / `SPACY_MODEL_DIR` / `WN_DATA_DIR`，或确认 `wn_data/`、`stanza_models/`、`spacy_models/` 就在仓库根目录。 |
