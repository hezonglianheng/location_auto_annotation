[返回项目说明](../../../README.md) · [文档导航](../../../README.md#文档导航)

[← 分析工具总览](../README.md) · [spaCy 句法分析](../spacy_analysis/README.md) · [模型下载手册](../../utils/download/README.md)

# stanza_analysis 句法分析（Stanza）

用 [Stanza](https://github.com/stanfordnlp/stanza) 给中文句子做**分词、词性标注、依存句法分析**，把逐词结果写成文本与 CSV，并画出每句的依存树和全次运行的统计图（SVG）。这个板块只做离线分析，不调用 LLM，不修改输入文件；默认写入 `analyze_results/grammar_analysis/`。

## 依赖、设备与模型

- **Python 依赖**：`stanza==1.14.x`、`matplotlib==3.11.x`（已写入 `pyproject.toml` / `uv.lock`）。
- **推理设备固定 CPU**：脚本显式传 `device="cpu"`、`use_gpu=False`，与 `config.py` 的 `LTP_DEVICE = "cpu"` 同一口径；有 GPU 也不会自动上卡。
- **模型不在仓库里**：默认下载/加载目录由 `config.py` 的 `STANZA_MODEL_DIR` 决定，即项目根目录下的 `stanza_models/`（已加入 `.gitignore`）。`--model-dir` 默认直接取该配置；配置会优先读 `STANZA_MODEL_DIR` 环境变量，未设置时用 `<仓库根目录>/stanza_models/`。
- **语言**：默认简体中文 `zh-hans`，可用 `--lang` 指定或用 `STANZA_LANG` 环境变量覆盖。

首次使用先下载模型（默认 CPU、默认 `zh-hans`）：

```bash
# 推荐：根目录统一下载脚本（下载到 config.STANZA_MODEL_DIR，默认 stanza_models/）
python -m utils.download.download_stanza_models

# 或临时指定其他模型目录
python -m utils.download.download_stanza_models --model-dir /path/to/stanza_models
```

`analyze_stanza.py --download-model` 仍然可用，但它委托根目录 `utils/download/download_stanza_models.py` 的共享实现，不再维护第二套下载逻辑：

```bash
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model
```

### 共享索引 `resources.json` 与镜像

`resources.json` 是整个模型目录共享的多语言索引。默认下载只在索引缺失时自动补下载；索引已存在时直接复用，**不会自动更新或修复**。若 Stanza 升级后索引与模型版本不匹配，或索引损坏、缺少目标语言，可显式刷新共享索引，再下载/校验当前语言模型：

```bash
python analyze_tools/stanza_analysis/analyze_stanza.py \
  --download-model --refresh-resources --lang zh-hans
```

`--refresh-resources` 必须与 `--download-model` 一起使用；刷新会更新整个模型目录共享的 `resources.json`，同目录其他语言之后加载也会使用新索引。**常规分析仍固定 `download_method=None`：不联网、不自动更新资源，只读本地模型。**

Stanza 1.14 的模型托管在 HuggingFace。若 `huggingface.co` 不可达，可先切镜像再下载（下载完模型后，分析阶段不需要联网）：

```powershell
# PowerShell
$env:HF_ENDPOINT = "https://hf-mirror.com"
python analyze_tools/stanza_analysis/analyze_stanza.py --download-model
```

```bash
# bash
HF_ENDPOINT=https://hf-mirror.com python analyze_tools/stanza_analysis/analyze_stanza.py --download-model
```

中文 `depparse` 依赖 `lemma` 处理器，所以默认处理器是 `tokenize,pos,lemma,depparse`；`tokens.csv` 和 JSON 中的 `LEMMA` 列就来自 `lemma` 处理器。

> 小贴心：`-h/--help` 只做轻量参数解析，不导入 `stanza`、`matplotlib` 或项目 `config`，看帮助不会触发模型加载。真正下载/分析时才加载模型、绘图库和配置。

## 怎么用

```bash
# 单个句子；默认输出到 analyze_results/grammar_analysis/<时间戳>/
python analyze_tools/stanza_analysis/analyze_stanza.py \
  --sentence "他从屋里走出来。"

# 文本文件：UTF-8（可带 BOM），每行一个句子，空行跳过
python analyze_tools/stanza_analysis/analyze_stanza.py \
  --input-file sentences.txt -o analyze_results/grammar_try

# 只分析前 100 个非空句子
python analyze_tools/stanza_analysis/analyze_stanza.py \
  --input-file sentences.txt --limit 100

# 指定 SVG 中文字体（默认自动探测微软雅黑/黑体/Noto CJK 等）
python analyze_tools/stanza_analysis/analyze_stanza.py \
  --sentence "他从屋里走出来。" --font C:/Windows/Fonts/msyh.ttc
```

### 参数速查

| 参数 | 含义 | 默认 |
| --- | --- | --- |
| `--sentence TEXT` | 分析单个句子 | 与 `--input-file` 二选一 |
| `--input-file PATH` | UTF-8 文本，每行一句，空行跳过 | 与 `--sentence` 二选一 |
| `-o, --output-dir DIR` | 输出目录；**必须尚不存在** | `analyze_results/grammar_analysis/<YYYYmmdd_HHMMSS>/` |
| `--lang LANG` | Stanza 语言模型 | `zh-hans`，可被 `STANZA_LANG` 覆盖 |
| `--model-dir DIR` | Stanza 模型目录 | `config.STANZA_MODEL_DIR`（通常是 `stanza_models/`） |
| `--font PATH` | SVG 使用的中文字体 `.ttf`/`.ttc` | 自动探测系统 CJK 字体 |
| `--download-model` | 只下载/检查当前语言模型，然后退出，不做分析 | 默认关闭 |
| `--refresh-resources` | 刷新模型目录共享的 `resources.json`，必须与 `--download-model` 同用 | 默认关闭 |
| `--limit N` | 只分析输入文件前 N 个非空句子；`0` 表示不限制 | 全部 |

输出目录约定与 `analyze_tools` 其他板块一致：**目标目录必须尚不存在**。程序先写同目录临时目录，全部成功后再整体发布，失败不会留下半成品目录。

## 输出文件

```text
<输出目录>/
├── analysis.txt               # 人读报告：输入信息、每句原句、逐词表、对应 SVG 文件名
├── analysis.jsonl             # 一句一行，含输入行号、原句与全部词条字段，便于程序处理
├── tokens.csv                 # 拍平的逐词表（UTF-8 BOM，Excel 可直接打开）
├── metadata.json              # 语言、处理器、CPU、模型目录、输入方式、句数/词数
├── sentences/sentence_001.svg …  # 每句一张依存树
├── pos_distribution.svg       # 本次运行的词性分布
└── deprel_distribution.svg    # 本次运行的依存关系分布
```

| 文件 | 内容 |
| --- | --- |
| `analysis.txt` | 人读报告：输入信息、每句原句、逐词 `ID/TOKEN/LEMMA/UPOS/XPOS/HEAD/DEPREL`、对应 SVG 文件名 |
| `analysis.jsonl` | 一句一行，含输入行号、原句与全部词条字段 |
| `tokens.csv` | 拍平的逐词表，逗号分隔 CSV（UTF-8 BOM） |
| `metadata.json` | 语言、处理器、CPU、模型目录、输入方式、句数/词数 |
| `sentences/sentence_001.svg …` | 每句一张依存树：词形、UPOS、词编号、依存弧方向与 `deprel`，`HEAD=0` 标为 `ROOT` |
| `pos_distribution.svg` | 全次运行的词性分布 |
| `deprel_distribution.svg` | 全次运行的依存关系分布 |

## 读数小提示

- 机器可读的逐词表是 `tokens.csv`（逗号分隔）；`analysis.txt` 里的人读表格用制表符对齐，方便终端查看。
- 一个输入行通常产生一句。程序启用 `tokenize_no_ssplit=True`，避免 Stanza 在行内再次切句；若模型仍切出多句，会按顺序全部保留，并在文本报告中标出“第 N 句”。
- `HEAD` 为 0 表示根；非法 head 按 `ROOT` 处理并在 stderr 提示。
- SVG 通过 matplotlib 的 Agg 后端生成，文字默认转成路径（`svg.fonttype=path`），换机器打开不依赖本机字体；生成时仍需本机有可用的中文字体，找不到会警告。
- 长句会按词数自动加宽、缩小字号；依存弧按重叠情况分层，极长句的弧线仍可能较密。

## 退出码与排错

- `0`：成功（或 `--download-model` 成功）。
- `2`：参数、输入、模型加载、下载或输出目录错误；错误信息写 stderr。

常见问题：

| 现象 | 排查 |
| --- | --- |
| 提示找不到模型 | 先运行 `python analyze_tools/stanza_analysis/analyze_stanza.py --download-model` 或根目录下载脚本；确认 `STANZA_MODEL_DIR` / `--model-dir` 指向实际目录 |
| 下载失败/超时 | 检查网络；必要时设置 `HF_ENDPOINT=https://hf-mirror.com` 后重试 |
| 索引过期或损坏 | 用 `--download-model --refresh-resources --lang zh-hans` 显式刷新 |
| SVG 中文变方框或警告 | 用 `--font` 指定本机可用的中文字体文件，如 `C:/Windows/Fonts/msyh.ttc` |
| 输出目录已存在 | 换一个新目录名，工具不会覆盖已有目录 |

## 测试

离线测试不下载模型、不依赖真实语料，使用伪造的 Stanza `Document` 与临时目录：

```bash
python -m unittest discover -s tests -p "test_stanza_analysis.py" -v
```
