# 配置体系总览（`config_files/`）

[项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [配置编辑器](../config_editor/README.md) · [依存规则编写说明](dependency_rules.md) · [语义角色词网配置编写说明](role_lexeme.md)

`config_files/<配置目录名>/` 保存一套完整的语料配置：配置元数据、抽取词表与规则、语义角色约束、替换规则以及标注材料都收在同一个配置目录下。`extract`、`replace`、`annotate`、`evaluate` 与浏览器配置编辑器都按“配置目录”定位配置。本文说明目录约定、各文件职责、旧词表兼容、自定义配置、语言一致性与内置配置的当前就绪状态。

## 先读配置指南

- 编写 `extract/dependency_rules.json5`（锚点、后端分支、依赖模式、角色与排错）：[依存规则文件编写说明](dependency_rules.md)。
- 编写 `extract/role_lexeme.json5`（英文词网根词、角色检查范围、验证步骤）：[语义角色词网配置编写说明](role_lexeme.md)。
- 在浏览器里查看/编辑配置、新建配置目录：[配置编辑器说明](../config_editor/README.md)。

## 配置目录即标识

所有命令通过 `--corpus-type` 选择 `config_files/<目录名>/` 下的配置目录，**目录名就是配置标识，不根据文件名、`display_name` 或其他字段自动判断**；未知或缺失目录直接报错，不回退到其他配置。

| 内置配置目录 | `--corpus-type` 可选值（英文不区分大小写） | 当前就绪状态（以仓库当前文件为准） |
| --- | --- | --- |
| `localization`（默认，方位词） | `方位词`、`localization`、`location`、`loc` | 抽取、替换、特征、图式、判定表均已配置 |
| `direction`（趋向动词） | `趋向动词`、`direction`、`dir`、`direction_verb` | 仅抽取链路已配置；替换与标注仍需补齐，见下文“配置就绪状态” |

- `--corpus-type` 在流水线中省略时使用默认的 `localization`；在 `config_editor` 中省略时动态展示 `config_files/` 下所有带合法 `config.json5` 的配置目录。
- 内置旧别名仅保留过渡映射；如果 `config_files/` 下出现与旧别名同名的真实目录，会停止并说明冲突，不会静默择一。
- **自定义配置**：可以新建任意合法名称的配置目录（例如 `config_files/english_loc/`），无需修改代码枚举；`--corpus-type english_loc` 即可选中。目录名须通过 `validate_profile_name`（拒绝 Windows 保留名、隐藏/临时目录、路径分隔符、旧别名冲突名等）。也可以用配置编辑器左侧“新建配置目录”入口创建空白模板或复制已有配置。

## `config.json5` 与语言一致性

每个配置目录根部必须有 `config.json5`，只允许两个字段：

| 字段 | 说明 |
| --- | --- |
| `display_name` | 界面与提示中展示的显示名，不影响配置标识 |
| `language` | 该配置的语料语言（如 `cmn`、`eng`、`jpn`；支持语言别名与 BCP 47 写法） |

示例：[`localization/config.json5`](../../config_files/localization/config.json5) · [`direction/config.json5`](../../config_files/direction/config.json5)。

显式传入 `--language` 时必须与配置 `config.json5` 声明的 `language` 一致（按 [`language_check.py`](../../utils/corpus/language_check.py) 的别名规则规范化后比较），同一次运行混用不同语言的配置会被拒绝。未显式指定时使用配置声明的语言；Stanza / spaCy 模型与角色词网都随该语言选择。

## 目录结构与文件职责

```text
config_files/<配置目录名>/
├── config.json5            # display_name / language（目录名是配置标识）
├── alter_rules.json5       # replace 阶段的机械替换规则（annotate 诊断同读）
├── extractable.txt         # extract 阶段的判据片段
├── extract/
│   ├── vocab.json5         # 规则 anchors 的唯一词表
│   ├── dependency_rules.json5
│   ├── role_lexeme.json5
│   └── split_rules.json5   # 可选：分词修正表，缺失时跳过
└── annotate/
    ├── feature_classes.json5 / feature_examples.json5
    ├── schema_table.json5 / schema_examples.json5
    ├── judge_examples.json5
    └── judge_table.csv     # 判定表，矩阵表格 + 源码两种视图
```

各文件的职责与示例：

- **`config.json5`**：配置元数据，见上文。示例：[方位词](../../config_files/localization/config.json5)、[趋向动词](../../config_files/direction/config.json5)。
- **`extract/vocab.json5`**：`dependency_rules.json5` 的锚点词表，内容为非空字符串数组；规则加载时只扫描规则文件所在目录，并要求恰好一份可用词表。示例：[`localization/extract/vocab.json5`](../../config_files/localization/extract/vocab.json5)、[`direction/extract/vocab.json5`](../../config_files/direction/extract/vocab.json5)。
  - **旧词表兼容**：新布局统一使用 `extract/vocab.json5`。为兼容尚未迁移的自定义配置，若同目录没有 `vocab.json5` 而只有唯一一份旧的 `extract/*_vocab.json5`（如 `<类型>_vocab.json5`），仍会读取；`vocab.json5` 与任何旧 `*_vocab.json5` 并存、或旧词表超过一份时直接报错，绝不静默择一。旧布局示例见 [归档配置](../../archive/legacy_config/)（如存在）。
- **`extract/dependency_rules.json5`**：Stanza / spaCy 两套后端的依存规则、锚点词性过滤与角色声明；字段与写法见[依存规则编写说明](dependency_rules.md)。示例：[`localization`](../../config_files/localization/extract/dependency_rules.json5)、[`direction`](../../config_files/direction/extract/dependency_rules.json5)。
- **`extract/role_lexeme.json5`**：按角色检查词网语义的配置；修改后把 `version` 加 1，旧语料不会自动重判。写法见[语义角色词网配置编写说明](role_lexeme.md)。示例：[`localization`](../../config_files/localization/extract/role_lexeme.json5)、[`direction`](../../config_files/direction/extract/role_lexeme.json5)。
- **`extract/split_rules.json5`**：可选的分词修正表；目录没有该文件时按空配置运行，不自动生成。当前仅在 [`localization`](../../config_files/localization/extract/split_rules.json5) 中提供。
- **`alter_rules.json5`**：`replace` 阶段按组定义关注词与替换词的对应关系；留空时不产出候选句对。示例：[方位词](../../config_files/localization/alter_rules.json5)、[趋向动词](../../config_files/direction/alter_rules.json5)。
- **`extractable.txt`**：`extract` 阶段用于 LLM 筛选的可提取性判据片段，位于配置目录根部。示例：[方位词](../../config_files/localization/extractable.txt)、[趋向动词](../../config_files/direction/extractable.txt)。
- **`annotate/`**：语义特征类别/示例、图式表/示例、判定示例与 `judge_table.csv` 判定表；其中 `feature_classes.json5` 定义特征字段，`schema_table.json5` 定义图式与匹配条件，`judge_table.csv` 允许只列部分 schema，保留 `#` 注释、BOM、换行与空格。

`extract/vocab.json5` 与 `extract/*_vocab.json5` 的发现规则、`dependency_rules.json5` 的字段约束都以 `extract/role_extract/` 下的当前实现为准；两者与本文不一致时以代码为准并同步更新文档。

## 配置就绪状态

- **`localization`（方位词）**：`config.json5`、抽取词表/规则/角色词网/分词修正、`alter_rules.json5`、`extractable.txt` 与 `annotate/` 下的特征类别、图式表、判定示例和判定表均已配置，可用于完整流水线。
- **`direction`（趋向动词，当前仓库实际内容）**：配置目录名、`language` 为 `cmn`，抽取链路已具备 `extract/vocab.json5`（8 个锚点词）、`extract/dependency_rules.json5`（Stanza 与 spaCy 两个后端分支）与 `extract/role_lexeme.json5`（`version: 3`，仅启用 `figure` 的 `physical` 检查，`ground`/`event` 关闭）；`extract/split_rules.json5` 不存在（可选项，运行时跳过切分修正）。但 **`alter_rules.json5` 的 `groups` 为空**，`annotate/feature_classes.json5` 的 `classes` 为空、`annotate/schema_table.json5` 的 `schemas` 为空、`annotate/judge_examples.json5` 为空列表，`annotate/judge_table.csv` 仅有占位表头（`feature_examples.json5` 与 `schema_examples.json5` 提供填写示例）。因此 `direction` 目前**只适合抽取，不可视为替换/标注开箱即用**；跑 `replace`/`annotate` 前需要先补齐替换规则、特征类别、图式表与判定材料，增量修改后按指南验证并整批重跑。

## 修改配置后的通用提醒

- 改 `extract/split_rules.json5` 会改变 token 下标，旧结果不能增量续跑；改 `role_lexeme.json5` 后递增 `version`，旧语料不会自动重判。
- 规则/词表/角色词网保存前都会做结构与编译校验；具体字段和验证命令见[依存规则编写说明](dependency_rules.md)与[语义角色词网配置编写说明](role_lexeme.md)。
- 配置目录之间相互独立；共享的 `system_prompt/` 位于配置目录之外，不随配置目录复制。
