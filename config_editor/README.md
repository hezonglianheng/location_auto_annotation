# config_editor：浏览器配置编辑器

用本地浏览器编辑 `config_files/` 下的配置与提示词文件。模块只负责配置编辑，不进入
`extract → replace → annotate → evaluate` 流水线。

## 启动

```bash
uv sync --locked --extra editor --extra llm
python -m config_editor
```

可选参数：

```bash
python -m config_editor --corpus-type localization   # 只看方位词
python -m config_editor --corpus-type direction      # 只看趋向动词
python -m config_editor --port 8765                  # 固定端口
python -m config_editor --no-browser                 # 不自动开浏览器（自动化测试/手动访问）
```

默认监听 `127.0.0.1`，启动后自动打开系统默认浏览器。`--help` 只导入标准库与轻量元数据，
不会加载 NiceGUI、spaCy 或 torch。

## 目录层级

左侧按“语料类型 → 模块 → 文件”展开：

```text
方位词 / 趋向动词
├── extract
│   ├── split_rules.json5
│   ├── dependency_rules.json5
│   ├── role_lexeme.json5
│   └── extractable.txt   # 实际位于 config_files/<类型>/ 根部
└── annotate              # 本期只展示，暂不支持编辑
```

`extractable.txt` 是提取阶段的提示词片段，逻辑上归 `extract`，实际路径仍由
`extract.llm_screen.sentence_screening.extractable_path()` 决定（类型目录根部）。

## 编辑与校验

- 表单修改只在内存中生效；点“保存”才写盘。
- 保存前复用现有加载器校验：
  - `load_split_config`；
  - `load_rule_set` + `DependencyRuleEngine`（spaCy `validate=True` 编译）；
  - `load_role_lexeme`。
- 校验失败不覆盖原文件；临时文件写在目标同目录，保证依存规则能发现同目录唯一的
  `*_vocab.json5`。
- 写入使用同目录临时文件 + `os.replace`，并检测编辑期间的外部修改。
- 同一进程内按文件加锁：多标签页同时保存/删除同一文件时只有一个成功，另一个会收到冲突提示。
- 保存期间继续修改表单或提示词不会丢失：修改先暂存，保存结束后写回并保持“未保存”状态。
- 读取时统一把 CRLF 归一成 LF（避免 CodeMirror 偏移错位），保存时恢复原 CRLF；BOM 也按原文件保留。
- 删除文件前备份到 `config_files/.config_editor_backups/`，并同样检测外部修改。
- 关闭服务时会检查其他仍打开的标签页（含未应用的源码草稿）是否有未保存修改。
- 默认模式会检查 `webbrowser.open()` 的返回值；打不开浏览器时明确报错并停止服务，`--no-browser` 是显式例外。

## JSON5 注释

- 源码预览默认只读；点“编辑源码/注释”打开可编辑对话框，可加入 `//`、`/* */` 注释。
- 注释按“下一个结构元素”的路径保存（文件头、对象键、数组下标、容器尾部、文件尾）。
  表单修改后重新渲染时会带回这些注释。
- 表单保存会规范化缩进、引号与尾逗号，不保证与原文件逐字一致；如果只在预览里改注释、
  不动表单，可以直接保存原文本。
- 注释归属是启发式的：在数组中间插入/删除元素时，后续元素上的注释可能跟着位置移动。

## 跨操作系统

- 只使用 Python 标准库与 NiceGUI 浏览器模式，不使用 pywebview、Tk/Qt 原生窗口或系统命令。
- 路径统一用 `pathlib.Path`，展示路径统一正斜杠；文件编码 UTF-8（提示词兼容 BOM）。
- 文件替换用 `os.replace`，临时文件与目标同目录，Windows/Linux/macOS 行为一致。
- 没有图形浏览器的服务器环境：Linux 缺少 `DISPLAY`/`WAYLAND_DISPLAY` 时直接报错退出；
  `--no-browser` 只作为自动化测试/手动访问的显式逃生口，不改变“桌面浏览器工具”的定位。

## 代码结构

| 文件 | 职责 |
| --- | --- |
| `cli.py` | 轻量 argparse、回环地址/浏览器检查、空闲端口 |
| `repository.py` | 文件白名单、路径推导、快照、原子写入、删除备份 |
| `json5_document.py` | JSON5 数据 + 路径注释的解析/渲染 |
| `validation.py` | 复用现有加载器与 spaCy 编译校验 |
| `session.py` | 单文件编辑会话、脏状态、保存/重载/删除 |
| `templates.py` | 缺失文件的新建骨架 |
| `ui/app.py` | NiceGUI 启动与主页面 |
| `ui/editor.py` | 目录树、表单/预览、保存/删除/退出 |
| `ui/prompt.py` | `extractable.txt` 文本框 |
| `ui/split.py`、`ui/lexeme.py`、`ui/dependency.py` | 三类 JSON5 表单 |
| `ui/forms_common.py` | 表单共用控件与 `RIGHT_ATTRS` 助手 |
