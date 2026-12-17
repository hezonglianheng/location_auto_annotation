# encoding: utf8
"""配置编辑器的浏览器主框架：目录树、文件状态、表单区与源码预览区。

每个浏览器标签页都会新建一份 :class:`EditorPage`，因此不同标签页的未保存修改互不
影响。文件读写全部经由 :class:`~config_editor.session.EditorSession` 与
:class:`~config_editor.repository.Workspace`，本模块不拼路径、不直接读写磁盘。

界面只依赖 NiceGUI 与标准库，不使用任何平台特有 API，Windows / Linux / macOS 的
桌面浏览器都能正常使用。

页面装配/主题/文档/表单渲染拆分在 ``editor_view``，事件与保存/新建/关闭流程拆分在
``editor_actions``；本模块保留公开类 :class:`EditorPage` 与既有模块级入口。
"""

from __future__ import annotations

from typing import Any

from nicegui import ui  # noqa: F401 —— 保留 ``config_editor.ui.editor.ui`` 供测试/旧代码访问

from config_editor.repository import Workspace
from config_editor.session import EditorSession
from config_editor.types import FileKey
from config_editor.ui.editor_actions import EditorActionsMixin
from config_editor.ui.editor_view import (  # noqa: F401
    CLOSED_MESSAGE,
    EDITOR_HEIGHT,
    JSON5_RENDERERS,
    MISSING_SUFFIX,
    SOURCE_WARNING,
    UNSUPPORTED_LABEL,
    _OPEN_PAGES,
    _render_message,
    render_form,
)
from config_editor.ui.editor_view import EditorViewMixin

__all__ = ["EditorPage"]


class EditorPage(EditorViewMixin, EditorActionsMixin):
    """一个浏览器标签页的界面与状态。"""

    def __init__(
        self,
        workspace: Workspace,
        corpus_types: tuple[str, ...] | list[str] | None,
        *,
        allow_create: bool = True,
        dynamic_profiles: bool = False,
        static_resources_ready: bool = True,
    ) -> None:
        self.workspace = workspace
        self.allow_create = bool(allow_create)
        self._dynamic_profiles = bool(dynamic_profiles)
        self._static_resources_ready = bool(static_resources_ready)
        self._theme_script_ready = False
        self._theme_dark = False
        selected = workspace.corpus_types if corpus_types is None else tuple(corpus_types)
        # 兼容旧别名；目录树与 FileKey 一律使用规范配置目录名。
        self.corpus_types = tuple(
            workspace.canonical_corpus_type(name) for name in selected
        )
        self.session: EditorSession | None = None
        self.prompt_textarea: ui.textarea | None = None
        self.create_dialog: Any = None
        self._node_keys: dict[str, FileKey] = {}
        self._busy = False
        self._closed = False
        self._deferred_data: Any = None
        self._deferred_prompt: str | None = None
        _OPEN_PAGES.add(self)
