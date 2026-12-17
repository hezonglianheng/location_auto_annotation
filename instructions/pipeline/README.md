# 流水线手册：用 `pipeline.py` 串起三阶段

`pipeline.py` 是仓库根目录的“总调度台”：它不重写提取、替换、标注的内部逻辑，而是先做一轮严格的路径、参数与冲突预检，再按固定顺序启动子进程 `extract → replace → annotate`。它不会调用 `evaluate` 或 `analyze_tools`，也不会接受 `annotate --graph single|alter_check` 这两个诊断图——这些都有独立入口。

[返回项目说明](../../README.md) · [文档导航](../../README.md#文档导航)

> 模块内部的参数、输出字段和算法细节请看各自手册：[extract](../extract/README.md)、[replace](../replace/README.md)、[annotate](../annotate/README.md)、[evaluate](../evaluate/README.md)。本页只讲“怎么把它们串起来、怎么写配置、预检管什么、出错怎么查”。

## 它如何工作

1. **固定顺序，连续截取**：阶段顺序永远是 `extract → replace → annotate`。`--from-stage` 默认 `extract`，`--to-stage` 默认 `annotate`；你可以只跑中间连续的一段（例如 `replace → annotate`），但不能反向、跳段或重复阶段。
2. **一次预检，全有或全无地启动**：流水线先统一检查参数、输入文件、配置文件、输出后缀、已存在产物、输入与输出是否指向同一文件、`annotate` 特殊选项组合等。任何一项失败都会打印 `参数错误：...` 并返回退出码 `2`，此时**一个子阶段都不会启动**，也不会创建输出目录。
3. **逐段执行，失败即停**：预检通过后，按选中顺序逐段执行 `python <stage>`。每段开始前会打印 `[阶段名] 完整命令`；某阶段退出码非零时，立即打印失败提示并返回同一个退出码，后面的阶段不会启动。
4. **不做事后清理**：流水线本身不回滚、不删除已经写出的文件；失败阶段是否留下临时或半成品由该阶段自己的写入策略决定，已成功完成阶段的主产物会原样保留。
5. **预检不等于能跑通**：`--dry-run` 只保证路径和参数层面自洽，不会验证模型配置键是否存在、密钥是否可用、网络是否连通、WordNet/句法模型是否下载完毕，也不会解析输入 JSONL 的业务内容。

## 快速上手

以下示例都约定在**仓库根目录、已安装依赖的虚拟环境**中执行。`data/raw.jsonl`、`results/...` 和 `my-model` 都是占位名称，请换成自己的真实文件与 `model_config/models.json` 里的模型配置键。

### 完整三阶段预检与运行

```bash
# 预检：只打印将执行的三条命令，不执行、不建目录、不调模型
python pipeline.py \
  --source data/raw.jsonl \
  --corpus-type localization \
  --extract-model my-model \
  --replace-model my-model \
  --annotate-args '["--model", "my-model", "--limit", "10", "--batch", "off"]' \
  --dry-run
```

确认命令无误、并且模型/凭据/词表/句法模型都准备好后，去掉 `--dry-run` 就是正式运行：

```bash
python pipeline.py \
  --source data/raw.jsonl \
  --corpus-type localization \
  --extract-model my-model \
  --replace-model my-model \
  --annotate-args '["--model", "my-model", "--limit", "10", "--batch", "off"]'
```

`--limit 10 --batch off` 是为了先做小样本同步试跑；默认输出位置见下面的路径表。PowerShell 5.1 对单引号 JSON 数组的双引号处理不稳定，可合并为单行并用 `\"` 转义，或直接改用 `--config` JSON5（推荐）。

### 只跑单个阶段

```bash
# 只跑 extract：--source 必填，--extracted 指定提取产物路径
python pipeline.py --from-stage extract --to-stage extract \
  --source data/raw.jsonl \
  --extracted results/location_corpus.jsonl \
  --extract-model my-model

# 只跑 replace：从已有原句 JSONL 开始
python pipeline.py --from-stage replace --to-stage replace \
  --extracted results/location_corpus.jsonl \
  --pairs results/location_pairs.jsonl \
  --replace-model my-model

# 只跑 annotate：从已有句对 JSONL 开始
python pipeline.py --from-stage annotate --to-stage annotate \
  --pairs results/location_pairs.jsonl \
  --output results/location_annotated.jsonl \
  --annotate-args '["--model", "my-model", "--limit", "10", "--batch", "off"]'
```

目标文件已经存在时，预检会默认拦下；确认要覆盖时再加 `--overwrite`。

### 分段接力

```bash
# extract + replace，下一步再单独跑 annotate
python pipeline.py --from-stage extract --to-stage replace \
  --source data/raw.jsonl \
  --extracted results/location_corpus.jsonl \
  --pairs results/location_pairs.jsonl \
  --extract-model my-model \
  --replace-model my-model

# 从已有原句开始跑 replace + annotate
python pipeline.py --from-stage replace --to-stage annotate \
  --extracted results/location_corpus.jsonl \
  --pairs results/location_pairs.jsonl \
  --output results/location_annotated.jsonl \
  --replace-model my-model \
  --annotate-args '["--model", "my-model", "--batch", "off"]'
```

### 用 JSON5 配置文件

`pipeline_config/full.example.json5` 是一份带注释的完整模板，可以直接复制到 `pipeline_config/` 下修改（示例里的相对路径本来就是为了相对于配置文件所在目录解析的）：

```bash
cp pipeline_config/full.example.json5 pipeline_config/my_pipeline.json5
# 编辑 pipeline_config/my_pipeline.json5：把 data/raw.jsonl 等路径和模型键改成自己的
python pipeline.py --config pipeline_config/my_pipeline.json5 --corpus-type localization --dry-run
```

只跑其中一段时，配合 `--from-stage` / `--to-stage` 即可；未被选中的模块字典即使写得有问题也会被完全忽略。配置字段逐项说明见下文[`--config` JSON5 模式](#--config-json5-模式)。

## 命令行参数速查

| 参数 | 默认值 | 作用与注意点 |
| --- | --- | --- |
| `--from-stage {extract,replace,annotate}` | `extract` | 起始阶段；只能与 `--to-stage` 组成向后连续区间 |
| `--to-stage {extract,replace,annotate}` | `annotate` | 结束阶段；起点晚于终点会报错 |
| `--corpus-type <值>` | `localization` | 选择 `config_files/<目录名>/`；支持内置目录与自定义合法目录名，见下文 |
| `--source <路径>` | 无 | 原始文章 JSONL 文件或目录；**从 `extract` 开始必填**；目录只扫描直属 `*.jsonl` |
| `--extracted <路径>` | `results/<前缀>_corpus.jsonl` | `extract` 输出 / `replace` 输入 |
| `--pairs <路径>` | `results/<前缀>_pairs.jsonl` | `replace` 输出 / `annotate` 输入 |
| `--output <路径>` | `results/<前缀>_annotated.jsonl` | `annotate` 输出的标注 JSONL |
| `--filter-config <路径>` | `config_files/<类型>/extract/dependency_rules.json5` | 提取规则；若位于 `config_files/<某配置>/` 内，必须与 `--corpus-type` 指向同一配置目录 |
| `--extract-model <键>` | 不传 | 映射为 `extract --screen-model`；仅 `extract` 被选中时生效；不能与 `--extract-args` 里的 `--screen-model` 同时出现 |
| `--replace-model <键>` | 不传 | 映射为 `replace --model`；仅 `replace` 被选中时生效；不能与 `--replace-args` 里的 `--model` 同时出现 |
| `--annotation-engine {staged,all-in-one}` | 不传，由 `--graph` 决定（默认 `pair`） | 兼容旧入口，映射为 `annotate --engine`；与 `--annotate-args` 的 `--graph` 冲突时按 `annotate` 的规则报错 |
| `--extract-args <JSON>` | 不传 | 透传给 `extract` 的 JSON 字符串数组 |
| `--replace-args <JSON>` | 不传 | 透传给 `replace` 的 JSON 字符串数组 |
| `--annotate-args <JSON>` | 不传 | 透传给 `annotate` 的 JSON 字符串数组；`--model` / `--models` / `--graph` 等标注参数都从这里走 |
| `--overwrite` | 关闭 | 允许覆盖各阶段已存在产物；**绝不**允许覆盖输入；会传给 `replace` / `annotate` 子命令 |
| `--dry-run` | 关闭 | 只预检并打印命令，不执行子阶段、不建输出目录、不调用模型 |
| `--config <路径>` | 不传 | 读取 JSON5 配置文件；与多数模块级 CLI 参数互斥，见下文 |

`pipeline.py --help` 不加载模型、不调用 LLM（但仍需要当前 Python 环境能导入项目依赖，例如 `json5`），适合先确认参数名和选项。

### 阶段范围与默认路径

| 起始阶段 | 首个输入参数 | 不传时的默认输入 | 本阶段主产物 | 默认产物路径 |
| --- | --- | --- | --- | --- |
| `extract` | `--source`（必填） | 无 | `--extracted` | `results/<前缀>_corpus.jsonl` |
| `replace` | `--extracted` | `results/<前缀>_corpus.jsonl` | `--pairs` | `results/<前缀>_pairs.jsonl` |
| `annotate` | `--pairs` | `results/<前缀>_pairs.jsonl` | `--output` | `results/<前缀>_annotated.jsonl` |

`<前缀>` 的规则：`localization` 使用历史前缀 `location`（所以是 `location_corpus.jsonl` 等），其他内置或自定义配置目录使用规范化目录名本身（例如 `direction_corpus.jsonl`、`english_loc_corpus.jsonl`）。相邻阶段默认会自动首尾相接；如果只跑 downstream 阶段，就要注意它读取的是哪个上游文件，必要时显式传 `--extracted` / `--pairs` / `--output`。

### 路径与相对路径规则

- **始终从仓库根目录运行**，项目未打包，多阶段共享相对路径与配置目录约定。
- **命令行里显式传入的相对路径**按**当前工作目录**解析（`Path(...).resolve()`）；默认的 `results/` 输出、默认规则和配置路径按**仓库根目录**定位。两者混用时最省心的方法就是留在仓库根目录执行。
- **`--config` 配置文件里的相对路径**一律按**该配置文件所在目录**解析（`~` 会展开），包括 `src_path`、`filter_config_path`、`vocab_config_path`、`tgt_path`、`out_file`、`out_dir`、`alter_rules`、`reference_file`、`log_dir`、`batch_cache`、`sync_cache` 等。配置文件本身只有 `out_name` 例外：它必须是**纯文件名**（不能带目录，且以小写 `.jsonl` 结尾）。
- 路径支持空格和中文；预检会比较真实路径、符号链接和硬链接是否指向同一文件。

### `--corpus-type` 与配置目录

- 内置配置：`localization`（默认，方位词），常用别名 `方位词`、`location`、`loc`（英文别名不区分大小写）；`direction`（趋向动词），常用别名 `趋向动词`、`dir`、`direction_verb`。
- 也可以在 `config_files/<目录名>/` 下放自定义配置目录，目录名就是配置标识；它需要合法的 `config.json5`（至少声明 `display_name` 和 `language`）。目录名不合法、目录缺失或别名冲突都会直接报错，不会静默回退到其他配置。
- 配置文件里的 `extract.screen_kind` 与 `--filter-config` 所属的配置目录也会与 `--corpus-type` 交叉校验，不一致直接报错。语言与具体规则由配置目录声明，模型和词网按该语言选择；详见[配置文件与目录总览](../config_files/README.md)。
- **运行趋向动词前要自行检查配置就绪度**：当前 `config_files/direction/alter_rules.json5` 的 `groups` 为空，`annotate/feature_classes.json5`、`schema_table.json5`、`judge_table.csv` 也还是待填骨架；提取词表和依存规则虽已存在，但完整替换/标注链路并未开箱即用。可以用[配置编辑器](../config_editor/README.md)或手工补齐后再跑。

### 模型参数与透传参数 `--*-args`

- **模型键**：`--extract-model`、`--replace-model` 以及 `--annotate-args` 里的 `--model` / `--models` 接收的都是 `model_config/models.json` 顶层的**配置键**（不是服务商型号字符串）。省略模型参数时由子阶段使用自己的默认键（当前默认 `deepseek-flash`，也需要在 `models.json` 中准备好同名条目）。模型参数只对**被选中**的阶段生效，未选中阶段的模型参数不校验也不会注入子命令。
- **冲突规则**：`--extract-model` 与 `--extract-args` 中的 `--screen-model`（包括 `--screen-model=...` 或前缀缩写）不能同时用；`--replace-model` 与 `--replace-args` 中的 `--model` 同理。值不能是空字符串。
- **JSON 数组格式**：`--extract-args`、`--replace-args`、`--annotate-args` 的值必须是**字符串数组的合法 JSON**，例如 `'["--model", "my-model", "--limit", "10"]'`。空字符串、非数组、含非字符串项都会报 `--<阶段>-args 必须是 JSON 字符串数组`。
- **不能覆盖流水线托管的参数**：透传数组里不得出现 `--corpus`、`--corpus-type`、`--out-file`、`--out-dir`、`--overwrite`、`--engine`、`-t`、`--tgt_path`、`-o`、`--out_name`、`-f`、`--filter_config_path`；`extract` 的 `-t` / `-o` / `-f` 短选项形式也不允许。
- **涉及路径规划的参数必须写全名**：`--batch-cache`、`--batch`、`--models`、`--model`、`--no-llm`、`--no-pairs-csv`、`--batch-resume`、`--graph`、`--reference-file`、`--vocab_config_path`、`--alter-rules`、`--print-prompt`、`--sync-cache`、`--sync-resume` 不能用前缀缩写，否则可能绕过预检而被直接拒绝。
- **`annotate` 专用检查**：`--graph` 只接受正式图 `pair`、`synonym`、`all_in_one`（默认 `pair`）；诊断图 `single` / `alter_check` 会被拒绝，请直接运行 `python -m annotate --graph single|alter_check --corpus <原句.jsonl>`。`--sync-resume` 必须搭配 `--sync-cache`。`--print-prompt` 是离线预览，不写标注结果、CSV、summary 和 Batch sidecar，因此预检不检查 `annotate` 的输出路径后缀和已存在状态；其余输入与上游产物检查照常。`--model` 与 `--models`、多模型与 `--no-llm` 等组合由 `annotate` 自身规则校验。
- 透传参数中的相对路径会原样交给子命令，由子命令按当前工作目录解释；同样建议在仓库根目录执行。声明为输入的文件（如 `--reference-file`、`--vocab_config_path`、`--alter-rules`）会参加输入/输出同文件检查。

### 覆盖保护与输入/输出同文件保护

- **默认拒绝覆盖**：选中的任一阶段主产物已存在（或者存在但不是普通文件），或者 `annotate` 本轮会同步写出的 `.csv`、`.summary.json`、多模型原始结果文件等已存在，预检会在启动任何子阶段之前直接报错，提示加 `--overwrite` 或换输出路径。所有选中阶段一次性检查，所以“第一个阶段能跑、但第三个阶段输出已存在”也会整体拦下。
- **输出后缀**：阶段主产物必须使用小写 `.jsonl` 后缀（`.JSONL` 也会被拒绝）。
- **输入永远不能被覆盖**：即使加了 `--overwrite`，任何输出路径与任何输入（原始文章、上游结果、规则/词表、配置文件本身、配置里声明的输入文件、`reference_file`、标注读取的配置表/示例/提示词/模型配置、Batch/sync 缓存 sidecar 等）指向同一文件（含符号链接、硬链接别名），或者两个输出互相撞车，也会报错拒绝。配置模式下 `pipeline_config` 文件本身也在保护范围内，不会被某个输出顺手覆盖。
- **目录输入建议单独指定输出目录**：`--source` 传目录时只读取该目录直属 `*.jsonl`；源目录和结果目录混在一起容易让后续运行分不清文件，也更容易撞名。
- **`--overwrite` 的传递**：`pipeline.py` 会把它继续传给 `replace` 和 `annotate` 子命令；`extract` 没有 `--overwrite` 开关，是否放行由流水线预检把关，通过后由 `extract` 自己的写入流程处理。独立运行 `extract` 时输出目录 `-t` 必须已存在；通过 `pipeline.py` 从 `extract` 开始时，若预检全部通过，流水线会在正式执行前自动创建提取输出目录（`--dry-run` 不会创建）。

### `--dry-run` 预检清单

`--dry-run` 会做且只做下面这些事：

- 校验阶段范围、`--corpus-type` 配置目录及其元数据；
- 校验 `--source`（文件或目录是否存在、目录下是否有 `.jsonl`）、起始阶段输入是否存在、提取规则是否存在、规则词表能否发现、`--filter-config` / `screen_kind` 与配置目录是否一致；
- 解析并校验 `--*-args` JSON、托管参数/缩写保护、模型参数冲突、`annotate` 图与 `--sync-resume` 等组合约束；
- 解析 `--config` JSON5，检查顶层结构、选中阶段的键和值类型、配置声明的输入文件是否存在、上下游 `corpus` 是否与上游输出一致；
- 计算所有阶段输出、标注附属产物和 Batch/sync sidecar 路径，检查后缀、已存在覆盖冲突、输入/输出别名冲突和输出互撞；
- 打印 `[extract] ...` / `[replace] ...` / `[annotate] ...` 命令，返回 `0`。

它**不会**：启动子进程、创建任何目录（包括提取输出目录）、读取输入 JSONL 内容、检查模型配置键或凭据、访问网络、加载/下载词网或句法模型。所以 `--dry-run` 通过后正式运行仍可能因为模型/凭据/资源缺失或配置表未填而在子阶段失败。

## `--config` JSON5 模式

### 基本约定

- 配置文件是 JSON5（支持注释和尾逗号），UTF-8 读取；**重复键会直接报错**。顶层必须是字典，且只能包含 `extract`、`replace`、`annotate` 三个键；发现其他顶层键会报错并列出。
- **只解析和校验本次选中的阶段**。例如 `--from-stage extract --to-stage extract` 时，`replace` / `annotate` 两节即使类型不对或拼错字段也会被完全忽略；但顶层未知键和前两节以外的结构问题不受此豁免影响。
- 所有字段都可以写 `null` 表示“不传该参数、使用子阶段默认值”。`corpus_type` 和 `overwrite` 是流水线全局参数，只能通过命令行指定：配置里写 `null` 占位没问题，写成非 `null` 会报错提示改用 `--corpus-type` / `--overwrite`。
- 字段名**不要带 `--` 前缀**，按下表写蛇形键名；未知键会报错并列出该阶段支持的键。布尔开关写 `true` / `false`；整数字段不接受布尔值或字符串；文件路径若写成相对路径，按**配置文件所在目录**解析。
- **不能和模块级 CLI 参数混用**：使用 `--config` 时，不能再从命令行传 `--source`、`--extracted`、`--pairs`、`--output`、`--filter-config`、`--extract-model`、`--replace-model`、`--annotation-engine`、`--extract-args`、`--replace-args`、`--annotate-args`；这些值请写进配置文件。仍可从命令行传的有 `--config`、`--from-stage`、`--to-stage`、`--corpus-type`、`--overwrite`、`--dry-run`。
- 配置里的上下游衔接：若同时选中 `extract` 和 `replace`，`replace.corpus` 如果填写就必须与 `extract` 产物是同一文件，否则报“与 extract 输出不一致”；若同时选中 `replace` 和 `annotate`，`annotate.corpus` 同理必须与 `replace` 输出一致。只跑下游阶段且省略 `corpus` 时，会按默认 `results/<前缀>_corpus.jsonl` 或 `results/<前缀>_pairs.jsonl` 读取。

### `extract` 配置键

| 配置键 | 类型 / 默认 | 对应行为与子阶段参数 |
| --- | --- | --- |
| `src_path` | 路径字符串；选中 `extract` 时必填 | 流水线 `--source`；原始文章 JSONL 文件或目录 |
| `filter_config_path` | 路径字符串；省略/null 时用 `config_files/<类型>/extract/dependency_rules.json5` | 提取规则；若写在 `config_files/<某配置>/` 下必须与 `--corpus-type` 一致 |
| `vocab_config_path` | 字符串或字符串数组；null 表示自动推导 | 可重复传 `--vocab_config_path <路径>`；每个文件必须存在，相对配置目录解析 |
| `tgt_path` | 路径字符串；省略/null 时用仓库根 `results/` | 提取产物目录；目录不存在时会在正式执行前创建 |
| `out_name` | 纯文件名，必须小写 `.jsonl`；省略/null 时用 `<前缀>_corpus.jsonl` | 提取产物文件名，不能带目录 |
| `no_llm_screen` | 布尔；默认 `false` | `true` 时传 `--no-llm-screen` |
| `screen_model` | 模型键字符串；null 不传 | 映射到 `extract --screen-model` |
| `screen_workers` | 整数 | `--screen-workers` |
| `screen_batch_size` | 整数 | `--screen-batch-size` |
| `screen_kind` | 配置目录名；null 不传 | `--screen-kind`；必须与 `--corpus-type` 规范化结果及规则所属配置一致 |
| `extract_workers` | 整数 | `--extract-workers` |
| `filter_workers` | 整数 | `--filter-workers` |
| `sentence_dedup_window` | 整数 | `--sentence-dedup-window` |

### `replace` 配置键

| 配置键 | 类型 / 默认 | 对应行为与子阶段参数 |
| --- | --- | --- |
| `corpus` | 路径字符串；只跑 `replace` 且省略/null 时默认 `results/<前缀>_corpus.jsonl` | 输入原句 JSONL；同时选中 `extract` 时必须等于提取产物 |
| `out_file` | 路径字符串，必须小写 `.jsonl`；省略/null 时用 `results/<前缀>_pairs.jsonl` | 句对输出，传给 `--out-file` |
| `alter_rules` | 路径字符串，文件必须存在；null 不传 | `--alter-rules`，不传时由 `replace` 使用配置目录默认替换表 |
| `model` | 模型键字符串；null 不传 | 映射到 `replace --model` |
| `workers` | 整数 | `--workers` |
| `chunk_size` | 整数 | `--chunk-size` |
| `batch_size` | 整数 | `--batch-size` |
| `limit` | 大于 0 的整数；null 不传 | `--limit` |
| `limit_mode` | `sequential` / `random` / `proportional` / `aligned`；null 不传 | `--limit-mode` |
| `seed` | 大于等于 0 的整数；null 不传 | `--seed` |
| `reference_file` | 路径字符串，文件必须存在；null 不传 | `--reference-file`，用于 `aligned` 对齐抽样 |
| `log_dir` | 路径字符串；null 不传 | `--log-dir`，相对配置目录解析 |
| `no_llm` | 布尔；默认 `false` | `true` 时传 `--no-llm`（未检查句对不能进入标注） |

`replace` 的抽样组合也会在配置解析时检查：`reference_file` 只能配合 `limit_mode` 省略或 `aligned`，且不能与 `seed` 同用；`limit_mode: "aligned"` 必须同时给 `reference_file`；`limit_mode` 或 `seed` 只能在设置 `limit` 时使用；`limit` 必须大于 0，`seed` 必须大于等于 0。

### `annotate` 配置键

| 配置键 | 类型 / 默认 | 对应行为与子阶段参数 |
| --- | --- | --- |
| `graph` | `pair` / `synonym` / `all_in_one`；默认 `pair` | `--graph`；`single` / `alter_check` 是诊断图，配置模式会拒绝 |
| `engine` | `staged` / `all-in-one`；null 由 `graph` 决定 | 映射到流水线 `--annotation-engine`，子命令收到 `--engine` |
| `list_graphs` | 布尔；只能为 `false`（或省略/null） | 配置模式会跑上游链路，不支持只列图；`true` 会报错，请直接运行 `python -m annotate --list-graphs` |
| `corpus` | 路径字符串；只跑 `annotate` 且省略/null 时默认 `results/<前缀>_pairs.jsonl` | 输入句对 JSONL；同时选中 `replace` 时必须等于替换产物 |
| `alter_rules` | 路径字符串；正式图必须为 null | 只供诊断图 `alter_check` 用；正式图填非 null 会报错 |
| `out_file` | 路径字符串，必须小写 `.jsonl`；与 `out_dir` 二选一 | 标注输出 JSONL，传给 `--out-file` |
| `out_dir` | 路径字符串；与 `out_file` 二选一 | 输出目录，内部使用默认文件名 `<前缀>_annotated.jsonl`，传给 `--out-file` 完整路径 |
| `max_requests` | 整数 | `--max-requests` |
| `batch_max_requests` | 整数 | `--batch-max-requests` |
| `limit` | 大于 0 的整数；null 用图默认（`pair`/`synonym` 100，`all_in_one` 1） | `--limit` |
| `limit_mode` | `sequential` / `random` / `proportional` / `aligned`；null 不传 | `--limit-mode` |
| `seed` | 大于等于 0 的整数；null 不传 | `--seed` |
| `reference_file` | 路径字符串，文件必须存在；null 不传 | `--reference-file`，用于 `aligned` 对齐 |
| `offset` | 大于等于 0 的整数；默认 `0` | `--offset` |
| `model` | 模型键字符串；与 `models` 二选一；null 不传 | `--model` |
| `models` | 非空、无重复的模型键数组；与 `model` 二选一；null 不传 | `--models <模型...>`；多模型时启用投票与原始结果目录 |
| `model_workers` | 整数 | `--model-workers` |
| `workers` | 整数 | `--workers` |
| `batch_inference` | 布尔；默认 `false` | `true` 时传 `--batch-inference` |
| `no_llm` | 布尔；默认 `false` | `true` 时传 `--no-llm` |
| `feature_deep` | 布尔；默认 `false`；`all_in_one` 不适用 | `true` 时传 `--feature-deep`；`graph: "all_in_one"` 时禁止为 `true` |
| `print_prompt` | 布尔；默认 `false`；只支持正式图 | `true` 时传 `--print-prompt` 离线预览；此时不检查标注输出后缀/已存在状态，也不生成 sidecar |
| `allow_retry` | `true` / `false` / `null`（默认 null 不传） | `true` 传 `--allow-retry`；`false` 传 `--no-allow-retry`；`null` 使用图默认 |
| `all_candidates` | 布尔；默认 `false` | `true` 时传 `--all-candidates` |
| `no_syntax` | 布尔；默认 `false` | `true` 时传 `--no-syntax` |
| `no_pairs_csv` | 布尔；默认 `false` | `true` 时传 `--no-pairs-csv` |
| `batch` | `auto` / `native` / `off`；默认 `auto` | `--batch <值>` |
| `batch_cache` | 路径字符串；null 时 `annotate` 用默认缓存路径 | `--batch-cache` |
| `batch_resume` | 布尔；默认 `false` | `true` 时传 `--batch-resume` |
| `batch_poll_seconds` | 有限数值；示例模板默认 `30.0` | `--batch-poll-seconds` |
| `batch_timeout_seconds` | 有限数值；示例模板默认 `86400.0` | `--batch-timeout-seconds` |
| `batch_chunk_size` | 整数；示例模板默认 `5000` | `--batch-chunk-size` |
| `sync_cache` | 路径字符串；null 不传 | `--sync-cache`，保存纯同步成功节点结果 sidecar |
| `sync_resume` | 布尔；默认 `false` | `true` 时传 `--sync-resume`；必须同时指定 `sync_cache` |

`annotate` 的额外组合检查：`model` 与 `models` 不能同时设置；`out_file` 与 `out_dir` 不能同时设置；`limit <= 0`、`offset < 0`、`seed < 0` 会拒绝；`limit_mode` 为 `sequential` / `random` / `proportional` 时必须同时设置 `limit`，`seed` 只能在设置 `limit` 时使用；`aligned` 必须给 `reference_file`，`reference_file` 只能配合省略或 `aligned` 的 `limit_mode` 且不能与 `seed` 同用；多模型 `models` 且 `no_llm: true` 时，只有同时 `print_prompt: true` 才允许。

完整可复制的字段示例与注释见 [`pipeline_config/full.example.json5`](../../pipeline_config/full.example.json5)。示例文件里的 `data/raw.jsonl` 等路径是占位值，运行前务必改成真实路径。

## 失败、产物保留与排错

### 失败时会发生什么

- **预检失败**（非零退出码 `2`，错误打印到 stderr）：不会运行任何阶段，不会新建提取输出目录，也不会修改已有文件。
- **子阶段失败**（退出码非零，流水线返回同一个退出码）：会打印 `[阶段] 失败，退出码 N；后续阶段未执行。`；后续阶段不执行；前面已完成阶段的产物和失败阶段已经写出的文件都保持原样，流水线不会自动删除或回滚。
- **如何续跑**：修复问题后，用 `--from-stage` 从失败阶段（或更早阶段）重新开始，并显式指定该阶段需要的输入/输出路径。如果重生成了上游产物或目标文件已存在，按提示决定换路径还是加 `--overwrite`；注意已完成的后期产物不会自动更新，可能仍是旧版本。
- 流水线不会自动重试模型或补跑失败条目；Batch 续跑、`evaluate.rerun` 等属于各阶段自己的能力，请查看对应手册。

### 常见错误与处理

| 现象 / 报错关键词 | 原因与处理 |
| --- | --- |
| `参数错误：起点不能晚于终点：extract → replace → annotate` | `--from-stage` 在 `--to-stage` 后面；改成向后连续区间，或只选择真正要跑的阶段 |
| `参数错误：从 extract 开始必须提供 --source` | 选中了 `extract` 却没给 `--source`；配置模式下则检查 `extract.src_path` 是否填写 |
| `找不到起始阶段输入：...` / `输入路径 ... 既不是文件也不是目录` | 起始阶段输入路径不存在，或 `--source` 写成了文件/目录之外的东西；检查路径和当前工作目录 |
| `输入目录没有 JSONL 文件：...` | `--source` 给了目录，但目录直属没有 `*.jsonl`；确认目录层级（不递归扫描） |
| `找不到提取规则文件：...` | `--filter-config` 或默认规则不存在；检查 `--corpus-type` 是否对应已有配置目录，必要时修正 `--filter-config` |
| `提取规则 ... 属于配置目录 ...，与 --corpus-type ... 不一致` / `--screen-kind ... 不一致` | 规则文件、`screen_kind` 和 `--corpus-type` 选了不同配置；让三者指向同一配置目录 |
| `找不到配置目录：...` / 配置目录校验错误 | `--corpus-type` 拼错、目录缺 `config.json5`，或用到了保留/不合法目录名；查看[配置文件手册](../config_files/README.md) |
| `输出已存在或不是文件：...；如需覆盖文件请加 --overwrite` | 目标产物或 `annotate` 附属产物已存在；换输出路径，或确认后加 `--overwrite`（输入文件仍不会被覆盖） |
| `输出路径 ... 与输入文件 ... 指向同一文件，不能覆盖原始语料` / `... 指向同一文件，请分别指定输出路径` | 输出撞上了输入、规则/配置文件、`reference_file`、缓存 sidecar，或两个输出互相重名；换独立输出路径（目录输入建议专用输出目录） |
| `阶段产物必须使用小写 .jsonl 后缀：...` | 主输出扩展名不是精确的小写 `.jsonl`；改文件名 |
| `--extract-args 必须是 JSON 字符串数组`（或 replace/annotate） | 数组不是合法 JSON、不是数组、含数字或空字符串；检查 Shell 引号和数组写法，或改用 `--config` |
| `... 不允许覆盖流水线参数：...` / `... 涉及路径规划的参数不能缩写：...` | 透传数组里出现了托管参数，或把路径规划选项写成了缩写；删掉托管参数，路径规划选项写全名 |
| `--extract-model 与 --extract-args 中的 --screen-model 不能同时使用` / `--replace-model 与 --replace-args 中的 --model 不能同时使用` | 同一个模型参数写了两遍；只保留顶层模型参数或透传数组中的一种 |
| `pipeline 仅支持正式句对标注图 (...) ；诊断图 ... 请直接运行 python annotate ...` | 把 `single` / `alter_check` 塞进了 `pipeline.py`；诊断图请用独立 `python -m annotate` 命令 |
| `annotate 的 --sync-resume 必须同时指定 --sync-cache` | `--annotate-args` 里补上同一个 `--sync-cache <路径>`，或用 `--config` 在 `annotate.sync_cache` 填写 |
| `读取 --config 需要安装 json5` / `无法读取 pipeline 配置` | 当前 Python 环境缺少 json5，或 JSON5 语法有误（包括重复键、注释/引号不配对）；在项目虚拟环境中运行并用编辑器检查语法 |
| `pipeline 配置 ... 顶层只能包含 extract/replace/annotate` / `不支持参数 '...'` / `键名不要带 --` | 配置结构写错或字段名拼错；对照 `pipeline_config/full.example.json5` 和上面的键表，注意字段不带 `--` |
| `使用 --config 时不能再显式传入 --source`（或其它托管参数） | `--config` 与模块级 CLI 参数混用了；把对应值移进配置文件，只保留 `--corpus-type` / `--overwrite` / `--from-stage` / `--to-stage` / `--dry-run` 等全局选项 |
| `配置文件 ... 的 replace.corpus 与 extract 输出不一致` / `annotate.corpus 与 replace 输出不一致` | 同时选中相邻阶段时，下游显式填写的输入和上游输出不是同一文件；删掉下游 `corpus` 让流水线自动衔接，或让两者路径一致 |
| `配置文件 ... 的 extract.src_path 必填` / `... 输入文件不存在` | 配置里缺少必填路径，或声明的规则/词表/reference 文件在配置目录相对路径下找不到 |
| `配置文件 ... 的 annotate.model 与 annotate.models 不能同时设置`（或 `out_dir` 与 `out_file`） | 二选一字段同时填写了；删掉其中一个 |
| `配置文件 ... 的 annotate.limit 必须是大于 0 的整数` / `offset` / `seed` 校验错误 | 配置模式对数值范围检查较严；按错误提示改成合法正数/非负数，或写 `null` 用子阶段默认 |
| `配置文件 ... 的 annotate.limit_mode=aligned 必须同时设置 reference_file` 等抽样组合错误 | 按上文抽样组合规则补齐 `reference_file`/`limit` 或移除冲突的 `seed`/`limit_mode` |
| `--dry-run` 明明通过，正式运行却报模型/密钥/资源错误 | 预检不检查模型键、凭据、网络、WordNet/句法模型；先按[快速安装](../../README.md#快速安装)和对应手册准备资源，再用小样本 `--limit` + `--batch off` 试跑 |
| 运行成功但 `direction` 没有产出句对/标注内容 | 检查 `config_files/direction/alter_rules.json5` 的 `groups` 和 `annotate/` 下特征/图式/判定表是否已经补齐；空替换表不会生成候选句对，空标注表只会走自由抽取/兜底路径 |

### 排错小提示

- 先跑 `--dry-run` 看它最终拼出的子命令；确认真实路径、模型键和阶段范围符合预期，再正式运行。
- 复杂引号或长参数优先用 `--config` JSON5；先在配置里用 `null` 留空，跑通后再逐步加参数。
- 预检报错时，错误信息会尽量给出出错路径或字段；先看是“输入找不到”“配置不一致”“输出撞车”还是“透传参数越界”，通常比直接改命令更快。
- 某阶段内部报错时，把流水线打印的子命令复制出来，在仓库根目录单独运行对应模块（参见各模块手册）；单独复现和加日志都更方便，且不会影响已完成的其它阶段产物。
