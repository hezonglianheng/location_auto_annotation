# spacy_analysis 句法分析

用 [spaCy](https://spacy.io/) 对中文句子做**分词、词性标注、依存句法分析**，
把逐词结果写成文本与 CSV，并生成依存树与统计图（SVG）。本板块只做离线分析，
不调用 LLM，不修改输入文件。默认输出板块目录为
`analyze_results/spacy_analysis/`。

## 依赖与模型

- Python 依赖：`spacy>=3.8,<3.9`、`spacy-pkuseg`、`matplotlib==3.11.x`
  （已写入 `pyproject.toml` / `uv.lock`）。
- 推理设备：**CPU**。加载模型前显式调用 `spacy.require_cpu()`；不会因为有 GPU
  而自动上卡，也不读取 `LTP_DEVICE` 环境变量。
- 模型不随仓库提供，默认名称与目录由 `config.py` 决定：
  - `SPACY_MODEL`：默认 `zh_core_web_sm`；
  - `SPACY_MODEL_DIR`：默认**项目根目录下的 `spacy_models/`**（已加入
    `.gitignore`），也可用 `SPACY_MODEL_DIR` 环境变量覆盖。

首次使用先下载模型：

```bash
# 推荐：根目录统一下载脚本（下载到 config.SPACY_MODEL_DIR，默认 spacy_models/）
python download_spacy_models.py

# 指定模型或目录
python download_spacy_models.py --model zh_core_web_sm --model-dir spacy_models

# 离线环境：直接使用本地模型 wheel
python download_spacy_models.py --wheel ./zh_core_web_sm-3.8.0-py3-none-any.whl
```

`analyze_spacy.py --download-model` 是同一共享下载实现的兼容入口：

```bash
python analyze_tools/spacy_analysis/analyze_spacy.py --download-model
python analyze_tools/spacy_analysis/analyze_spacy.py --download-model \
    --model en_core_web_sm --model-dir spacy_models
python analyze_tools/spacy_analysis/analyze_spacy.py --download-model \
    --wheel ./zh_core_web_sm-3.8.0-py3-none-any.whl --force
```

- `--version` 指定要下载的模型版本；省略时按当前 spaCy 版本查询官方兼容表。
- `--wheel` 使用本地 wheel，不联网；不能与 `--version` 同时使用。
- `--force` 强制重新下载/替换。
- 以上三个选项只能与 `--download-model` 一起使用。

**常规分析不会联网**：工具只在本地解析并加载
`config.SPACY_MODEL_DIR/<模型名>/`（或 `--model` 直接给出的本地目录），
要求目录内存在 `config.cfg` 与 `meta.json`。模型缺失时以退出码 `2` 结束，
提示实际路径和下载命令，不会自动下载、不会创建模型目录。

`-h/--help` 只做轻量参数解析，不导入 `spacy`、`matplotlib` 或项目 `config`；
只有真正下载/分析时才加载模型、绘图库和配置，便于快速查看帮助。

## 使用

```bash
# 单个句子；默认输出到 analyze_results/spacy_analysis/<时间戳>/
python analyze_tools/spacy_analysis/analyze_spacy.py \
    --sentence "他从屋里走出来。"

# 文本文件：UTF-8（可带 BOM），每行一个句子，空行跳过
python analyze_tools/spacy_analysis/analyze_spacy.py \
    --input-file sentences.txt -o analyze_results/spacy_try

# 只分析前 100 个非空句子
python analyze_tools/spacy_analysis/analyze_spacy.py \
    --input-file sentences.txt --limit 100

# 指定模型名/目录（需已下载）
python analyze_tools/spacy_analysis/analyze_spacy.py \
    --sentence "他从屋里走出来。" --model zh_core_web_sm --model-dir spacy_models

# 指定 SVG 中文字体（默认自动探测微软雅黑/黑体/Noto CJK 等）
python analyze_tools/spacy_analysis/analyze_spacy.py \
    --sentence "他从屋里走出来。" --font C:/Windows/Fonts/msyh.ttc
```

`-o/--output-dir` 沿用 `analyze_tools` 其他板块的约定：**目标目录必须尚不存在**；
不指定时使用 `analyze_results/spacy_analysis/<YYYYMMDD_HHMMSS>/`。程序先写同目录
临时目录，全部成功后再整体发布，失败不会留下半成品目录。发布使用平台的原子
no-replace 目录重命名；若平台缺少对应接口（例如部分 BSD），工具会拒绝发布并返回
退出码 `2`，而不是退回到可能覆盖并发创建目录的“检查后 rename”。

## 输出

| 文件 | 内容 |
| --- | --- |
| `analysis.txt` | 人读报告：模型/路径、输入信息、每句原句、逐词 `ID/TOKEN/LEMMA/UPOS/XPOS/HEAD/DEPREL`、对应 SVG 文件名 |
| `analysis.jsonl` | 一句一行，含输入行号、原句与全部词条字段；便于后续程序处理 |
| `tokens.csv` | 拍平的逐词表，逗号分隔 CSV（UTF-8 BOM，Excel 可直接打开） |
| `metadata.json` | 模型名/路径/语言、管道组件、CPU、输入方式、句数/词数、spaCy 版本 |
| `sentences/sentence_001.svg` … | 每句一张依存树：词形、UPOS、词编号、依存弧方向与 `deprel`，`HEAD=0` 标为 `ROOT` |
| `pos_distribution.svg` | 全次运行的词性分布 |
| `deprel_distribution.svg` | 全次运行的依存关系分布 |

说明：

- 机器可读的逐词表是 `tokens.csv`（逗号分隔）；`analysis.txt` 里的人读表格仍用制表符
  对齐，便于终端查看。
- spaCy 的 `token.head.i` 是整篇 Doc 的 0 基索引；本工具按 `doc.sents` 分句输出，
  并把 `HEAD` 转成**句内 1 基编号**。自指词（依存根）记为 `HEAD=0`；跨句或非法
  head 会按 ROOT 处理并在 stderr 提示。
- 一个输入行通常只产生一句；若解析器仍切出多句，会按顺序全部保留，并在文本报告中
  标出“第 N 句”。`--limit` 限制的是输入文件中的非空行数，不是分句后的输出数。
- 分句来源与 Stanza 板块不同：本工具直接使用 spaCy 模型产生的 `doc.sents`（依赖
  `parser`/`senter` 的 `SENT_START`）；Stanza 板块则启用 `tokenize_no_ssplit=True`，
  不额外拆分一行中的多句。两者不追求完全一致，跨板块比较时需注意这一差异。
- 中文模型可能没有 lemmatizer，此时 `LEMMA` 为空；工具不会用词形冒充词元。
- `DEPREL` 保留 spaCy 模型原始依存标签；不同模型的标签体系可能不同，本工具不做
  到 Stanza 标签的映射。
- SVG 通过 matplotlib 的 Agg 后端生成，文字默认转成路径（`svg.fonttype=path`），
  换机器打开不依赖本机字体；生成时仍需本机有可用的中文字体，找不到会警告。
- 长句会按词数自动加宽、缩小字号；依存弧按重叠情况分层，极长句的弧线仍可能较密。

## 退出码

- `0`：成功（或 `--download-model` 成功）。
- `2`：参数、输入、模型加载、下载或输出目录错误；错误信息写 stderr。

## 测试

离线测试不下载模型、不依赖真实语料，使用伪造的 spaCy `Doc` / `Span` 与临时目录：

```bash
python -m unittest discover -s tests -p "test_spacy_analysis.py" -v
```
