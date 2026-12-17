# config_editor：浏览器配置编辑器

[项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [配置体系总览](../config_files/README.md) · [依存规则编写说明](../config_files/dependency_rules.md) · [语义角色词网配置编写说明](../config_files/role_lexeme.md)

`config_editor` 用本地浏览器编辑 `config_files/` 下的配置目录与提示词文件。它只负责配置编辑，不进入 `extract → replace → annotate → evaluate` 流水线；配置目录的约定见[配置体系总览](../config_files/README.md)。

## 启动与依赖

在仓库根目录运行（项目要求 Python 3.11）：

```bash
uv sync --locked --extra editor --extra llm
python -m config_editor
```

编辑器依赖可选的 NiceGUI（`nicegui>=3.17.1,<4`）。使用 `uv` 时通过 `--extra editor` 安装；`requirements.txt` 只服务流水线、不包含编辑器依赖，若用 `pip` 环境需另行安装：

```bash
python -m pip install "nicegui>=3.17.1,<4"
```

缺少 NiceGUI 时启动会报错退出并提示安装命令。`python -m config_editor --help` 只导入标准库与轻量元数据，不会加载 NiceGUI、spaCy 或 torch。

## 命令行参数

```text
python -m config_editor [选项]
```

| 参数 | 说明 |
| --- | --- |
| `--corpus-type 配置目录` | 只编辑指定配置目录（接受目录名、内置旧别名如 `方位词`/`趋向动词`/`location`/`dir` 或合法自定义目录名）。省略时动态展示 `config_files/` 下所有带合法 `config.json5` 的配置目录，并在界面提供新建入口；显式指定时固定为该目录且**不显示新建入口** |
| `--host HOST` | 监听地址，默认 `127.0.0.1`；**只允许本机 IPv4 回环地址**（如 `127.0.0.1`、`localhost` 或 `127.x.x.x`） |
| `--port PORT` | 监听端口，默认 `0` 自动选择空闲端口；取值须在 `0~65535` |
| `--no-browser` | 不自动打开浏览器（无图形环境或自动化测试时显式使用） |
| `-h` / `--help` | 打印用法与示例后退出 |

示例：

```bash
python -m config_editor                          # 展示全部有效配置目录
python -m config_editor --corpus-type localization
python -m config_editor --corpus-type direction --port 8765
python -m config_editor --no-browser             # 手动访问终端打印的本地地址
```

启动后会打印本地地址。默认监听 `127.0.0.1`，服务就绪后自动打开系统默认浏览器；默认模式若打不开浏览器会明确报错并停止服务，`--no-browser` 是显式例外。未知或非法 `--corpus-type`、非法 `--host`/`--port` 会直接报错退出（退出码 2）。

## 界面与操作

- **左侧文件树**：按“配置目录 → `root` / `extract` / `annotate` → 文件”展开；可编辑白名单中的文件即使尚不存在也会列出并标注“缺失/可新建”，可点击新建骨架。未筛选配置目录时，文件树底部提供“新建配置目录”按钮；没有可编辑文件的模块显示“本期暂不支持编辑”。
- **右侧状态栏**：显示当前文件路径、“已存在/缺失”、“未保存修改”标记，以及“保存”“重新加载”“删除文件”按钮。切换文件或关闭编辑器前若有未保存修改会要求确认。
- **表单编辑区**：`dependency_rules.json5`、`role_lexeme.json5`、`split_rules.json5` 提供结构化表单；`dependency_rules.json5` 中 `rules`/`variants` 分别保留折叠状态、新增项默认展开；`extractable.txt` 为文本框；`judge_table.csv` 为矩阵表格；其余 JSON5 文件只提供源码入口。
- **只读源码预览与源码对话框**：右侧默认只读预览当前保存内容；点“编辑源码/注释”打开可编辑对话框，直接编辑最终写入磁盘的文本（支持 `//`、`/* */` 注释）。JSON5 文件的对话框提供“检查语法”按钮，仅用 `json5.loads` 检查注释、单引号、未加引号键、尾逗号、重复键、NaN/Infinity 与括号等基本语法，不应用修改、不写盘，也不替代保存前的业务校验；“应用”把草稿放回当前会话（只做解析，不写盘），失败会提示原因并留在对话框内。
- **非 `.txt` 文件提示**：选择或打开非 `.txt` 文件的源码入口时会弹出提醒：“本工具提供基本检查，但能否使用仍需要您自行保证”。
- **页面功能**：提取判据片段 `extractable.txt` 位于配置目录根部，实际路径由 `extract.llm_screen.sentence_screening.extractable_path()` 决定。

### 支持编辑的文件

| 文件（相对配置目录） | 编辑方式 | 保存前校验 |
| --- | --- | --- |
| `config.json5` | 仅源码 | 解析 JSON5；只允许 `display_name`/`language`，均为非空字符串且语言受支持 |
| `alter_rules.json5` | 仅源码 | 解析 JSON5；复用 `annotate.spatial_tools.validate_alter_rules` |
| `extractable.txt` | 文本框 | 纯文本；为空时保存只给警告，不拒绝 |
| `extract/vocab.json5` | 仅源码 | 解析 JSON5；须为非空字符串数组；空数组给“尚未就绪”警告；与同目录旧 `*_vocab.json5` 并存时拒绝保存 |
| `extract/dependency_rules.json5` | 表单 + 源码 | `load_rule_set` + `DependencyRuleEngine` 按所有已配置后端做 spaCy `validate=True` 编译校验 |
| `extract/role_lexeme.json5` | 表单 + 源码 | `load_role_lexeme`（按当前配置目录类型校验） |
| `extract/split_rules.json5` | 表单 + 源码 | `load_split_config`；为可选项，缺失时模板可新建 |
| `annotate/feature_classes.json5`、`feature_examples.json5`、`schema_table.json5`、`schema_examples.json5`、`judge_examples.json5` | 仅源码 | 解析 JSON5；不替代各阶段自身检查 |
| `annotate/judge_table.csv` | 矩阵表格 + 源码 | 复用 `annotate/spatial_tools.py` 的判定表规则；允许只列部分 schema，保留 `#` 注释、BOM、换行与空格，行列联动、对角线只读，对称格冲突会提示但不会静默改写对侧 |

共享的 `system_prompt/` 位于配置目录之外，不属于任何单套配置，不在编辑白名单内，也不会随配置复制。

## 说明文档入口

- 打开 `dependency_rules.json5` 或 `role_lexeme.json5` 时，顶部状态栏的“说明文档”按钮会在**独立的新标签页**打开项目共享的离线 HTML（`resource/editor_instruction/dependency_rules.html` / `role_lexeme.html`），内容来自 [`instructions/config_files/dependency_rules.md`](../config_files/dependency_rules.md) 与 [`instructions/config_files/role_lexeme.md`](../config_files/role_lexeme.md)；文档不随配置目录复制，缺失或本地静态资源不可用时只在页面上显示明确提示，不影响表单编辑与保存。
- 这两份离线 HTML 由 `python config_editor/tools/build_instruction_docs.py` 以 Pandoc 从 `instructions/config_files/` 构建（文件名与 URL 保持不变），静态资源已挂载时可通过 `/resource/editor_instruction/<文件名>.html` 访问。默认在 `PATH` 中查找 `pandoc`，也可用 `--pandoc PATH` 指定可执行文件；构建脚本会校验模板与 Lua 链接过滤器，并把两份指南互链改写为同目录 `.html`，外部链接在新标签页打开。

## 界面主题

- 顶栏提供全局亮/暗主题切换。主题通过同源 `localStorage`（键 `config_editor_theme`）记忆，并同时写入同主机 Cookie 以兼容默认随机端口重启；刷新/重启后保留上次选择，首次访问默认浅色。同源编辑器标签页与说明文档之间通过 `storage` 事件实时同步；说明文档在主题脚本缺失时显示禁用的“主题切换不可用”。
- 切换主题只更新 Quasar 暗色类、CSS 变量与两个 CodeMirror 实例的 `basicLight`/`basicDark` 主题，不会重建表单、不触发保存/重新加载，也不会丢失未保存修改或源码草稿。
- 主题脚本 `resource/js/theme.js` 缺失或注入失败时，“主题切换”按钮禁用并显示“主题切换不可用”，其余编辑功能不受影响。

## 新配置目录

未用 `--corpus-type` 限定时，左侧“新建配置目录”可输入新目录名和语言，并选择“空白模板”或复制一个已有配置：

- 新目录名会成为配置标识（`config_files/<目录名>/`）；须通过 `validate_profile_name`，不能与已有目录、Windows 保留名、隐藏/临时目录或旧别名冲突名冲突。
- 空白模板不会伪造可运行规则；创建后会明确提示哪些锚点词/规则尚未填写（未就绪）。`config.json5`、`extract/`、`annotate/` 与缺失文件按模板生成，补齐后可继续用编辑器编辑。空白模板默认语言为 `cmn`。
- 选择“复制自现有配置”时，编辑器会通过现有元数据解析读取来源 `config.json5` 的 `language` 并自动同步到语言输入框；切换复制来源会重新同步，切回“空白模板”会恢复默认语言 `cmn`。手动修改语言视为**显式覆盖**（对话框下方会给出提示）：之后选择/切换来源仍会校验来源元数据，但保留手动填写的语言；切回空白模板仍恢复默认。界面默认值仍是 `cmn`，服务器端 `create_profile(name, *, language, source)` 仍会严格校验语言与来源。
- 若来源配置缺失、含链接/越界、`config.json5` 损坏或语言不受支持，对话框会明确报错并阻止提交；后端 `create_profile` 同样再次校验来源存在性与元数据合法性，任何失败都不会创建目标目录。
- 复制只带受支持白名单内的文件（缺少可选 `extract/split_rules.json5` 不报错），不会复制共享的 `system_prompt/`；旧 `*_vocab.json5` 词表会迁移为唯一 `extract/vocab.json5`，源目录新旧词表并存或多份旧词表时直接拒绝；目标 `config.json5` 使用新目录名和所选语言，复制后两套配置相互独立。
- 新建会先在 `config_files/` 内的隐藏临时目录准备并校验全部文件，再以不覆盖方式发布；失败只清理本次临时目录，不会覆盖或删除已有内容。

```text
config_files/<配置目录名>/
├── config.json5            # display_name / language；目录名是配置标识
├── alter_rules.json5
├── extractable.txt
├── extract/
│   ├── vocab.json5         # 规则 anchors 的唯一词表
│   ├── dependency_rules.json5
│   ├── role_lexeme.json5
│   └── split_rules.json5   # 可选
└── annotate/
    ├── feature_classes.json5 / feature_examples.json5
    ├── schema_table.json5 / schema_examples.json5
    ├── judge_examples.json5
    └── judge_table.csv
```

各字段与旧词表兼容规则见[配置体系总览](../config_files/README.md)。

## 保存、校验与冲突

- 表单与文本框修改只在内存/会话中生效，点“保存”才写盘；校验失败不会覆盖原文件，提示会尽量把临时路径还原为配置内路径。
- 保存前按文件类型复用现有加载器做结构与业务校验（见上表）：`load_split_config`、`load_rule_set` + `DependencyRuleEngine`（spaCy `validate=True` 编译）、`load_role_lexeme`、元数据/词表校验、`validate_alter_rules` 与判定表检查。校验用的临时文件写在目标文件同目录，确保依存规则能发现同目录的 `vocab.json5`（旧布局唯一 `*_vocab.json5` 兼容，新旧并存会报错），校验后删除临时文件。
- 写入采用同目录临时文件 + `os.replace` 原子替换，并按编辑开始时的快照（SHA-256）检测编辑期间的外部修改；文件被其他程序改动或删除后会拒绝保存并提示重新加载。
- 同一进程内按文件加锁：多个标签页同时保存/删除同一文件时只有一个成功，另一个收到冲突提示；不同标签页的未保存修改互不影响。
- 保存期间继续编辑表单或提示词不会丢失：修改先暂存，保存完成后写回会话并保持“未保存”状态。
- 读取时统一把 CRLF 归一成 LF（避免编辑器偏移错位），保存时恢复原换行符；BOM 按原文件保留。文件编码为 UTF-8（提示词兼容 BOM）。
- 判定表 CSV 保存时若存在对称格冲突，会弹窗列出冲突并要求明确确认后才保存；编辑器不会自动改写对侧单元格。
- “关闭编辑器”会检查所有仍打开的标签页（含未应用的源码草稿与保存中的标签页）是否有未保存修改，确认后停止服务并显示“编辑器已关闭，可以关闭此浏览器标签页”。

## JSON5 注释

- 源码预览默认只读；点“编辑源码/注释”在对话框中加入或修改 `//`、`/* */` 注释，应用后作为当前文本参与预览与保存。
- 注释按“下一个结构元素”的路径保留（文件头、对象键、数组下标、容器尾部、文件尾）；表单修改后重新渲染时会带回这些注释。
- 表单保存会规范化缩进、引号与尾逗号，不保证与原文件逐字一致；只在源码对话框改注释、不动表单时保存原文本。
- 注释归属是启发式的：在数组中间插入/删除元素时，后续元素上的注释可能跟着位置移动。

## 删除与备份

- “删除文件”会二次确认；若当前存在未保存修改会提示也会丢失。删除前先把原文件复制备份到 `config_files/.config_editor_backups/`（按时间戳与唯一后缀命名），同样检测编辑期间的外部修改后再删除，并显示备份路径。
- `config.json5` 是配置目录可发现性的前提，禁止通过编辑器的普通删除操作删除（可编辑内容，但删除会被拒绝）。

## 监听地址与运行环境

- 只使用 Python 标准库与 NiceGUI 浏览器模式，不使用 pywebview、Tk/Qt 原生窗口或系统命令；Windows、Linux、macOS 桌面浏览器均可使用。
- 只监听本机 IPv4 回环地址（默认 `127.0.0.1`），不会对外网开放；路径统一用 `pathlib.Path`，展示路径统一正斜杠。
- 没有图形浏览器的服务器环境不会启动：Linux 缺少 `DISPLAY`/`WAYLAND_DISPLAY` 或系统默认浏览器不可用时报错退出。`--no-browser` 只作为自动化测试/手动访问的显式逃生口，不改变“桌面浏览器工具”的定位。
- 界面样式来自根目录 `resource/css/` 的本地离线 CSS（挂载 `/resource` 后以 `<link>` 引用，挂载失败时回退内联注入；文件缺失只记录日志并跳过）。
