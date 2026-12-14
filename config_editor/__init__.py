# encoding: utf8
"""config_files 的可视化配置编辑器。

模块入口见 ``python -m config_editor``；核心（文件发现、JSON5 注释保留、校验、
编辑会话）与 NiceGUI 浏览器界面分离，浏览器相关代码只在 ``config_editor.ui`` 中导入。
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
