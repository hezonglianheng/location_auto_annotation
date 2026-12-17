# encoding: utf8
"""配置编辑器的浏览器主框架：目录树、文件状态、表单区与源码预览区。

每个浏览器标签页都会新建一份 :class:`EditorPage`，因此不同标签页的未保存修改互不
影响。文件读写全部经由 :class:`~config_editor.session.EditorSession` 与
:class:`~config_editor.repository.Workspace`，本模块不拼路径、不直接读写磁盘。

界面只依赖 NiceGUI 与标准库，不使用任何平台特有 API，Windows / Linux / macOS 的
桌面浏览器都能正常使用。
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nicegui import ui
from nicegui.events import ValueChangeEventArguments

from config_editor.repository import Workspace
from config_editor.session import EditorSession
from config_editor.types import (
    MODULES,
    SOURCE_ONLY_KINDS,
    FileEntry,
    FileKey,
)

EDITOR_HEIGHT = "height: 60vh; min-height: 20rem;"
"""源码编辑框的高度；窄屏时仍保留最小高度。"""

MISSING_SUFFIX = "（缺失/可新建）"
"""缺失文件在目录树中的标注。"""

UNSUPPORTED_LABEL = "本期暂不支持编辑"
"""没有可编辑文件的模块（如 annotate）在目录树中的占位说明。"""

CLOSED_MESSAGE = "编辑器已关闭，可以关闭此浏览器标签页"
"""关闭服务后留给用户的提示。"""

SOURCE_WARNING = "本工具提供基本检查，但能否使用仍需要您自行保证"
"""直接编辑非 .txt 文件时按用户原文展示的告警。"""

_OPEN_PAGES: weakref.WeakSet[EditorPage] = weakref.WeakSet()
"""当前进程内仍存活的编辑器页面；用于关闭时检查其他标签页的未保存修改。"""

JSON5_RENDERERS: dict[str, tuple[str, str]] = {
    "split": ("config_editor.ui.split", "render_split"),
    "dependency": ("config_editor.ui.dependency", "render_dependency"),
    "lexeme": ("config_editor.ui.lexeme", "render_lexeme"),
}
"""配置类型 ->（模块名, 函数名）；表单渲染器由其它模块提供，这里做函数内延迟导入。"""


def _render_message(container: ui.element, title: str, detail: str = "", hint: str = "") -> None:
    """在容器内绘制一段说明（表单不可用时的原因）。"""
    with container:
        ui.label(title).classes("text-negative")
        if detail:
            ui.label(detail).classes("text-body2").style("white-space: pre-line;")
        if hint:
            ui.label(hint).classes("text-body2 text-grey-7")


def render_form(
    container: ui.element,
    session: EditorSession,
    on_change: Callable[[], None],
    *,
    project_root: Path | None = None,
) -> ui.textarea | None:
    """按文件类型在 ``container`` 内绘制表单。

    Args:
        container: 承载控件的容器（``ui.column`` 等）。
        session: 当前文件的编辑会话。
        on_change: 表单修改后的回调（无参数）。
        project_root: 项目根（用于读取共享说明文档）。

    Returns:
        ui.textarea | None: 提示词文件返回文本框，其它类型返回 ``None``。
    """
    kind = session.key.kind
    if kind == "csv":
        from config_editor.ui.csv_editor import render_csv_editor

        render_csv_editor(container, session, on_change)
        return None
    if kind == "prompt":
        from config_editor.ui.prompt import render_prompt

        return render_prompt(container, session.text, on_change)
    if session.parse_error is not None:
        _render_message(
            container,
            "当前文件不是有效的 JSON5，表单不可用。",
            session.parse_error,
            "请点击右侧“编辑源码/注释”修复后再使用表单。",
        )
        return None
    if kind in SOURCE_ONLY_KINDS:
        if kind == "config":
            hint = "config.json5 只提供源码入口；保存时会校验 display_name / language 限制。"
        elif kind == "vocab":
            hint = "vocab.json5 只提供源码入口；保存时会校验非空字符串数组。"
        else:
            hint = "该文件只提供源码入口；保存时会按 JSON5 解析校验。"
        _render_message(
            container,
            "此文件使用源码编辑。",
            hint,
            "请点击右侧“编辑源码/注释”修改内容。",
        )
        return None
    if not isinstance(session.data, dict):
        _render_message(
            container,
            "文件根节点不是对象，表单不可用。",
            "",
            "请使用“编辑源码/注释”直接修改。",
        )
        return None
    target = JSON5_RENDERERS.get(kind)
    if target is None:
        _render_message(container, f"未知的配置类型：{kind}")
        return None
    module_name, attribute = target
    try:
        renderer = getattr(importlib.import_module(module_name), attribute)
        if kind in {"dependency", "lexeme"}:
            renderer(container, session.data, on_change, project_root=project_root)
        else:
            renderer(container, session.data, on_change)
    except ImportError as exc:
        _render_message(container, "表单渲染器不可用。", str(exc), "可先使用“编辑源码/注释”直接修改。")
    except Exception as exc:  # noqa: BLE001 —— 渲染器出错不能拖垮整个页面
        _render_message(container, "表单渲染失败。", str(exc), "可先使用“编辑源码/注释”直接修改。")
    return None


class EditorPage:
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

    # ------------------------------------------------------------------ 构建

    def build(self) -> None:
        """绘制整页；由 ``@ui.page`` 的页面函数调用。"""
        from config_editor.ui.styles import load_local_styles, load_local_theme_script

        load_local_styles(self.workspace.root)
        self._theme_script_ready = load_local_theme_script(self.workspace.root)
        self.dark_mode = ui.dark_mode(False)
        with ui.column().classes("full-width q-gutter-md ce-app-root") as self.root:
            with ui.row().classes("full-width items-center justify-between ce-topbar"):
                ui.label("配置编辑器").classes("text-h6 text-weight-medium")
                with ui.row().classes("items-center q-gutter-sm"):
                    self.theme_button = ui.button(
                        "切换到暗色",
                        on_click=self._on_theme_button_clicked,
                    )
                    self.theme_button.props("flat no-caps")
                    if not self._theme_script_ready:
                        self.theme_button.set_text("主题切换不可用")
                        self.theme_button.set_enabled(False)
                    self.close_button = ui.button("关闭编辑器", on_click=self._on_close_clicked)
                    self.close_button.props("flat")
            with ui.row().classes("full-width items-start ce-main-row"):
                with ui.column().classes("ce-tree-col"):
                    self._build_tree_card()
                with ui.column().classes("ce-main-col"):
                    self._build_status_card()
                    self._build_body()
        try:
            ui.on("ce_theme", self._on_theme_event)
        except Exception:  # noqa: BLE001 —— 无客户端上下文时仍允许页面渲染
            pass
        self._build_source_dialog()
        self._build_confirm_dialog()
        self._build_create_dialog()
        self._render_session()

    def _build_tree_card(self) -> None:
        """左侧目录树：语料类型 → 模块 → 文件；底部提供新建配置目录入口。"""
        with ui.card().classes("full-width ce-tree-card ce-surface-card").props("flat bordered"):
            ui.label("配置文件").classes("text-subtitle1 text-weight-medium ce-card-title")
            self.tree = ui.tree(self._build_nodes(), on_select=self._on_tree_select)
            self.tree.classes("w-full ce-file-tree")
            self.tree.expand()
            self.create_button = None
            if self.allow_create:
                self.create_button = ui.button(
                    "新建配置目录",
                    icon="add",
                    on_click=self._on_create_clicked,
                )
                self.create_button.classes("w-full ce-create-entry")
                self.create_button.props("outline no-caps")

    def _build_status_card(self) -> None:
        """右侧顶部：当前文件路径、存在状态、未保存标记与操作按钮。"""
        with ui.card().classes("full-width ce-status-card ce-surface-card").props("flat bordered"):
            with ui.row().classes("full-width items-center q-gutter-sm"):
                self.path_label = ui.label("未选择文件").classes("text-subtitle1 text-weight-medium")
                self.exists_badge = ui.badge("已存在", color="positive")
                self.missing_badge = ui.badge("缺失/可新建", color="warning")
                self.dirty_badge = ui.badge("未保存修改", color="negative")
            with ui.row().classes("full-width items-center q-gutter-sm ce-status-actions"):
                self.save_button = ui.button("保存", on_click=self._on_save_clicked)
                self.save_button.props("unelevated no-caps")
                self.reload_button = ui.button("重新加载", on_click=self._on_reload_clicked)
                self.reload_button.props("flat")
                self.delete_button = ui.button("删除文件", on_click=self._on_delete_clicked)
                self.delete_button.props("flat color=negative")
                self.doc_link = ui.link(
                    "说明文档",
                    target="/resource/editor_instruction/dependency_rules.html",
                    new_tab=True,
                )
                self.doc_link.classes("ce-doc-link")
                self.doc_link.props('rel="noopener noreferrer"')
                self.doc_link.set_visibility(False)
                self.doc_missing_label = ui.label("").classes(
                    "ce-doc-missing text-warning text-body2"
                )
                self.doc_missing_label.set_visibility(False)

    def _build_body(self) -> None:
        """右侧主体：表单编辑区 + 只读源码预览区（窄屏上下堆叠）。"""
        with ui.row().classes("full-width items-start ce-body-row"):
            with ui.column().classes("ce-form-col"), ui.card().classes(
                "full-width ce-form-card ce-surface-card"
            ).props("flat bordered"):
                ui.label("表单编辑").classes("text-subtitle1 text-weight-medium ce-card-title")
                self.form_container = ui.column().classes("full-width")
            with ui.column().classes("ce-preview-col"), ui.card().classes(
                "full-width ce-preview-card ce-surface-card"
            ).props("flat bordered"):
                with ui.row().classes("full-width items-center justify-between q-gutter-sm"):
                    ui.label("源码预览（只读）").classes("text-subtitle1 text-weight-medium ce-card-title")
                    self.source_button = ui.button("编辑源码/注释", on_click=self._on_source_clicked)
                    self.source_button.props("flat")
                self.preview = ui.codemirror(value="", language="json", theme="basicLight")
                self.preview.classes("full-width ce-code-editor").style(EDITOR_HEIGHT)
                self.preview.disable()

    def _build_source_dialog(self) -> None:
        """可编辑的源码对话框；与只读预览是两个独立控件。"""
        with ui.dialog() as self.source_dialog, ui.card().classes(
            "full-width ce-dialog-card"
        ).props("flat bordered"):
            self.source_title = ui.label("编辑源码 / 注释").classes(
                "text-subtitle1 text-weight-medium ce-dialog-title"
            )
            ui.label("这里编辑的是最终保存到磁盘的文本；// 与 /* */ 注释会被保留。").classes(
                "text-body2 text-grey-7"
            )
            self.source_editor = ui.codemirror(
                value="",
                language="json",
                theme="basicLight",
                on_change=self._on_source_editor_change,
            )
            self.source_editor.classes("full-width ce-code-editor").style(EDITOR_HEIGHT)
            self.source_error = ui.label("").classes("text-negative text-body2")
            self.source_error.style("white-space: pre-line;")
            self.source_error.set_visibility(False)
            with ui.row().classes("full-width items-center justify-end q-gutter-sm"):
                self.source_check_button = ui.button(
                    "检查语法", on_click=self._on_source_check
                )
                self.source_check_button.props("flat")
                self.source_check_button.set_visibility(False)
                cancel_button = ui.button("取消", on_click=self._on_source_cancel)
                cancel_button.props("flat")
                ui.button("应用", on_click=self._on_source_apply).props("unelevated no-caps")

    def _build_create_dialog(self) -> None:
        """新建配置目录对话框；整页复用同一个实例。"""
        from config_editor.ui.create_config import CreateProfileDialog

        self.create_dialog = CreateProfileDialog(on_submit=self._on_create_submit)

    def _build_confirm_dialog(self) -> None:
        """二次确认对话框；整页复用同一个实例。"""
        with ui.dialog() as self.confirm_dialog, ui.card().classes(
            "full-width ce-dialog-card"
        ).props("flat bordered"):
            self.confirm_title = ui.label("").classes(
                "text-subtitle1 text-weight-medium ce-dialog-title"
            )
            self.confirm_message = ui.label("").classes("text-body2")
            self.confirm_message.style("white-space: pre-line;")
            with ui.row().classes("full-width justify-end q-gutter-sm"):
                self.confirm_cancel = ui.button("取消", on_click=lambda: self.confirm_dialog.submit(False))
                self.confirm_cancel.props("flat")
                self.confirm_ok = ui.button("确定", on_click=lambda: self.confirm_dialog.submit(True))
                self.confirm_ok.props("color=negative unelevated no-caps")

    # ------------------------------------------------------------------ 目录树

    @staticmethod
    def _node_id_for(key: FileKey) -> str:
        """文件节点的唯一 id；目录树刷新后保持不变，选中态与展开态因此不会丢。"""
        return f"file|{key.corpus_type}|{key.module}|{key.filename}"

    def _current_node_id(self) -> str | None:
        session = self.session
        return self._node_id_for(session.key) if session is not None else None

    def _build_nodes(self) -> list[dict]:
        """按“语料类型 → 模块 → 文件”生成目录树节点。"""
        entries = self.workspace.entries(self.corpus_types)
        grouped: dict[tuple[str, str], list[FileEntry]] = {}
        for entry in entries:
            grouped.setdefault((entry.key.corpus_type, entry.key.module), []).append(entry)
        self._node_keys = {}
        nodes: list[dict] = []
        for corpus_type in self.corpus_types:
            modules = list(MODULES)
            modules += [module for (owner, module) in grouped if owner == corpus_type and module not in modules]
            module_nodes: list[dict] = []
            for module in modules:
                children: list[dict] = []
                for entry in grouped.get((corpus_type, module), []):
                    node_id = self._node_id_for(entry.key)
                    self._node_keys[node_id] = entry.key
                    label = entry.key.filename if entry.exists else f"{entry.key.filename}{MISSING_SUFFIX}"
                    children.append({"id": node_id, "label": label})
                if not children:
                    children.append({"id": f"info|{corpus_type}|{module}", "label": UNSUPPORTED_LABEL})
                module_nodes.append(
                    {"id": f"module|{corpus_type}|{module}", "label": module, "children": children}
                )
            nodes.append({"id": f"type|{corpus_type}", "label": corpus_type, "children": module_nodes})
        return nodes

    def _refresh_tree(self) -> None:
        """重新读取工作区并刷新目录树（文件新建/删除后调用）。"""
        if self._dynamic_profiles:
            self.corpus_types = tuple(
                self.workspace.canonical_corpus_type(name)
                for name in self.workspace.corpus_types
            )
        self.tree.props["nodes"] = self._build_nodes()

    # ------------------------------------------------------------------ 状态刷新

    def _refresh_header(self) -> None:
        """刷新当前文件路径、存在/缺失状态、未保存标记与按钮可用性。"""
        session = self.session
        if session is None:
            self.path_label.set_text("未选择文件")
            self.exists_badge.set_visibility(False)
            self.missing_badge.set_visibility(False)
            self.dirty_badge.set_visibility(False)
            self.save_button.set_enabled(False)
            self.reload_button.set_enabled(False)
            self.delete_button.set_enabled(False)
            self.source_button.set_enabled(False)
            self._refresh_documentation(None)
            return
        self.path_label.set_text(session.display_path)
        self.exists_badge.set_visibility(session.exists)
        self.missing_badge.set_visibility(not session.exists)
        self.dirty_badge.set_visibility(session.dirty)
        self.save_button.set_enabled(True)
        self.reload_button.set_enabled(True)
        self.delete_button.set_enabled(
            session.exists
            and not (session.key.at_type_root and session.key.filename == "config.json5")
        )
        self.source_button.set_enabled(True)
        self._refresh_documentation(session.key.kind)

    def _refresh_documentation(self, kind: str | None) -> None:
        """按当前配置类型显示/隐藏“说明文档”链接或缺失提示。"""
        link = getattr(self, "doc_link", None)
        missing = getattr(self, "doc_missing_label", None)
        if link is None or missing is None:
            return
        from config_editor.ui.documentation import (
            documentation_filename,
            documentation_path,
            documentation_relative_path,
            documentation_url,
        )

        filename = documentation_filename(kind) if kind else None
        relative = documentation_relative_path(kind) if kind else None
        url = documentation_url(kind) if kind else None
        if not kind or filename is None or relative is None or url is None:
            link.set_visibility(False)
            missing.set_visibility(False)
            return
        if not self._static_resources_ready:
            link.set_visibility(False)
            missing.set_text(f"说明文档服务不可用：{relative}")
            missing.set_visibility(True)
            return
        path = documentation_path(self.workspace.root, kind)
        if path is None or not path.is_file():
            link.set_visibility(False)
            missing.set_text(f"说明文档缺失：{relative}")
            missing.set_visibility(True)
            return
        link.props(f"href={url}")
        link.set_text("说明文档")
        missing.set_visibility(False)
        link.set_visibility(True)

    # ------------------------------------------------------------------ 主题

    @staticmethod
    def _event_dark_value(event: Any) -> bool:
        """从主题事件中解析 ``dark`` 布尔值。"""
        args = getattr(event, "args", event)
        if isinstance(args, dict):
            return bool(args.get("dark", False))
        if isinstance(args, (list, tuple)):
            for item in args:
                if isinstance(item, dict) and "dark" in item:
                    return bool(item["dark"])
            if args:
                return bool(args[0])
            return False
        return bool(args)

    def _apply_theme(self, dark: bool, *, persist: bool = True) -> None:
        """应用亮/暗主题到 Quasar、CodeMirror 与浏览器存储，不触碰编辑会话。"""
        self._theme_dark = bool(dark)
        if getattr(self, "dark_mode", None) is not None:
            self.dark_mode.set_value(self._theme_dark)
        theme = "basicDark" if self._theme_dark else "basicLight"
        for editor_name in ("preview", "source_editor"):
            editor = getattr(self, editor_name, None)
            if editor is not None:
                editor.set_theme(theme)
                editor.update()
        button = getattr(self, "theme_button", None)
        if button is not None and self._theme_script_ready:
            button.set_text("切换到亮色" if self._theme_dark else "切换到暗色")
        if self._theme_script_ready:
            theme_name = "dark" if self._theme_dark else "light"
            method = "set" if persist else "apply"
            try:
                ui.run_javascript(
                    f"window.ceTheme && window.ceTheme.{method}({json.dumps(theme_name)});"
                )
            except Exception:  # noqa: BLE001 —— 无客户端连接时忽略脚本同步
                pass

    def _on_theme_button_clicked(self) -> None:
        """顶栏按钮：在亮色与暗色之间切换，并写入 localStorage。"""
        if self._closed or not self._theme_script_ready:
            return
        self._apply_theme(not self._theme_dark, persist=True)

    def _on_theme_event(self, event: Any) -> None:
        """接收浏览器端主题变化（初始读取 localStorage、其它标签页同步）。"""
        self._apply_theme(self._event_dark_value(event), persist=False)

    def _refresh_preview(self) -> None:
        """把只读预览同步为 ``session.text``。"""
        session = self.session
        text = session.text if session is not None else ""
        language = "json" if session is not None and session.is_json5 else None
        if self.preview.language != language:
            self.preview.set_language(language)
        if (self.preview.value or "") != text:
            self.preview.set_value(text)

    def _render_session(self) -> None:
        """按当前会话重建表单区，并刷新预览与顶部状态。"""
        session = self.session
        self.prompt_textarea = None
        self.form_container.clear()
        if session is None:
            with self.form_container:
                ui.label("请在左侧选择一个文件。").classes("text-grey-7")
        else:
            if session.key.kind == "prompt":
                on_change = self._on_prompt_change
            elif session.key.kind == "csv":
                on_change = self._on_csv_change
            else:
                on_change = self._on_form_change
            self.prompt_textarea = render_form(
                self.form_container,
                session,
                on_change,
                project_root=self.workspace.root,
            )
        self._refresh_preview()
        self._refresh_header()

    # ------------------------------------------------------------------ 表单回调

    def _on_form_change(self) -> None:
        """JSON5 表单修改：重渲染文本（保留注释）并刷新只读预览。"""
        session = self.session
        if session is None or self._closed:
            return
        if self._busy:
            # 保存线程正在使用当前数据；先暂存用户这次修改，保存结束后再写回。
            self._deferred_data = copy.deepcopy(session.data)
            return
        try:
            session.set_data(session.data)
        except Exception as exc:  # noqa: BLE001 —— 数据不合法时提示用户，不崩溃
            ui.notify(f"表单修改未能写回预览：{exc}", type="negative", multi_line=True, close_button=True)
            return
        self._refresh_preview()
        self._refresh_header()

    def _on_csv_change(self) -> None:
        """CSV 矩阵修改：会话文本已同步更新，这里刷新预览与未保存状态。"""
        if self._closed or self.root.is_deleted:
            return
        self._refresh_preview()
        self._refresh_header()

    def _on_prompt_change(self) -> None:
        """提示词文本框修改：直接更新 ``session.text`` 并刷新只读预览。"""
        session = self.session
        textarea = self.prompt_textarea
        if session is None or textarea is None or self._closed:
            return
        if self._busy:
            self._deferred_prompt = textarea.value or ""
            return
        result = session.set_text(textarea.value or "")
        if not result.ok:
            ui.notify(f"提示词修改未生效：{result.message}", type="negative", multi_line=True, close_button=True)
            return
        self._refresh_preview()
        self._refresh_header()

    # ------------------------------------------------------------------ 目录树回调

    async def _on_tree_select(self, event: ValueChangeEventArguments) -> None:
        """切换文件；有未保存修改时先确认。"""
        if self._closed:
            return
        node_id = event.value
        current_id = self._current_node_id()
        if node_id == current_id:
            return
        if self._busy:
            self.tree.select(current_id)
            return
        key = self._node_keys.get(node_id) if isinstance(node_id, str) else None
        if key is None:
            self.tree.select(current_id)
            return
        self._busy = True
        try:
            if not await self._confirm_discard("切换文件"):
                self.tree.select(current_id)
                return
            self._open_session(key)
        finally:
            self._busy = False

    def _warn_non_text(self, filename: str) -> None:
        """直接编辑非 .txt 文件时按用户原文告警。"""
        if not filename.lower().endswith(".txt"):
            ui.notify(
                SOURCE_WARNING,
                type="warning",
                multi_line=True,
                close_button=True,
            )

    def _open_session(self, key: FileKey) -> None:
        """读取磁盘内容并切换到指定文件。"""
        try:
            session = EditorSession(self.workspace, key)
        except Exception as exc:  # noqa: BLE001 —— 读盘失败时提示用户
            ui.notify(f"无法打开文件：{exc}", type="negative", multi_line=True, close_button=True)
            self.tree.select(self._current_node_id())
            return
        self.session = session
        self._deferred_data = None
        self._deferred_prompt = None
        self.tree.select(self._node_id_for(key))
        self._render_session()
        self._warn_non_text(key.filename)

    # ------------------------------------------------------------------ 源码对话框

    def _set_source_message(self, message: str, *, ok: bool | None = None) -> None:
        """在源码对话框内展示检查/应用结果；ok 控制正向或负向颜色。"""
        if ok is True:
            self.source_error.classes(remove="text-negative", add="text-positive")
        elif ok is False:
            self.source_error.classes(remove="text-positive", add="text-negative")
        self.source_error.set_text(message)
        self.source_error.set_visibility(bool(message))

    def _on_source_editor_change(self, _event: Any = None) -> None:
        """草稿变化后清除上一次检查/应用结果，避免旧提示误导当前内容。"""
        if getattr(self, "source_error", None) is not None and self.source_error.text:
            self._set_source_message("", ok=False)

    def _on_source_clicked(self) -> None:
        """打开源码对话框，初始内容为当前 ``session.text``。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        self._warn_non_text(session.key.filename)
        self.source_title.set_text(f"编辑源码 / 注释：{session.display_path}")
        self.source_editor.set_language("json" if session.is_json5 else None)
        self.source_editor.set_value(session.text)
        self.source_check_button.set_visibility(session.is_json5)
        self._set_source_message("", ok=False)
        self.source_dialog.open()

    def _on_source_check(self) -> None:
        """对当前源码草稿做 JSON5 基本语法检查；不应用修改、不写盘。"""
        session = self.session
        if session is None or self._closed or self._busy or not session.is_json5:
            return
        from config_editor.validation import validate_json5_syntax

        result = validate_json5_syntax(self.source_editor.value or "")
        self._set_source_message(result.message, ok=result.ok)
        ui.notify(
            result.message,
            type="positive" if result.ok else "negative",
            multi_line=not result.ok,
            close_button=True,
        )

    def _on_source_apply(self) -> None:
        """应用源码修改；解析失败时保留对话框并显示错误。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        result = session.set_text(self.source_editor.value or "")
        if not result.ok:
            self._set_source_message(result.message, ok=False)
            ui.notify(f"源码无法应用：{result.message}", type="negative", multi_line=True, close_button=True)
            return
        self._set_source_message("")
        self.source_dialog.close()
        self._refresh_preview()
        self._render_session()
        ui.notify("已应用源码修改；点“保存”后才会写盘。", type="info", close_button=True)

    def _on_source_cancel(self) -> None:
        """放弃源码对话框中的修改。"""
        self.source_dialog.close()

    # ------------------------------------------------------------------ 顶部按钮

    async def _on_save_clicked(self) -> None:
        """保存当前文件；保存前由核心做完整校验，CSV 冲突需明确确认。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        self._busy = True
        try:
            confirm_conflicts = False
            save_text = session.text
            if session.is_csv:
                conflicts = session.csv_conflicts(save_text)
                if conflicts:
                    details = "\n".join(
                        f"- {conflict.describe()}" for conflict in conflicts[:8]
                    )
                    if len(conflicts) > 8:
                        details += f"\n- ……另有 {len(conflicts) - 8} 处"
                    confirmed = await self._confirm(
                        "保存判定表（存在对称冲突）",
                        "判定表存在对称冲突；编辑器不会自动改写对侧：\n"
                        f"{details}\n"
                        "确定保留当前不对称内容并保存吗？也可以取消后显式编辑对侧。",
                        ok_text="仍然保存",
                    )
                    if not confirmed:
                        return
                    confirm_conflicts = True
                    # 确认期间若又有修改，新的文本需要重新走确认流程，不能沿用旧确认。
                    if session.text != save_text:
                        save_text = session.text
                        if session.csv_conflicts(save_text):
                            ui.notify(
                                "确认期间判定表又有修改且仍存在对称冲突，请重新点击保存。",
                                type="warning",
                                multi_line=True,
                                close_button=True,
                            )
                            return
                        confirm_conflicts = False
            try:
                # 只写点击保存（或确认）时的快照；保存期间用户继续编辑的内容
                # 留在会话中并保持 dirty，避免静默丢失或错误标记为已保存。
                result = await asyncio.to_thread(
                    session.save,
                    confirm_conflicts=confirm_conflicts,
                    snapshot_text=save_text,
                )
            except Exception as exc:  # noqa: BLE001 —— 校验器异常也要提示用户
                ui.notify(f"保存失败：{exc}", type="negative", multi_line=True, close_button=True)
                return
            if not result.ok:
                if result.needs_confirmation:
                    ui.notify(
                        result.message,
                        type="warning",
                        multi_line=True,
                        close_button=True,
                    )
                else:
                    ui.notify(
                        f"保存失败：{result.message}",
                        type="negative",
                        multi_line=True,
                        close_button=True,
                    )
                return
            message = result.message or "已保存。"
            if result.validation is not None and result.validation.message:
                message = f"{message}\n{result.validation.message}"
            if result.validation is not None and result.validation.warnings:
                warning_text = []
                if "empty_vocab" in result.validation.warnings:
                    warning_text.append("警告：vocab.json5 为空，当前配置尚未就绪。")
                if warning_text:
                    message = f"{message}\n" + "\n".join(warning_text)
            ui.notify(message, type="positive", multi_line=True, close_button=True)
            self._refresh_tree()
            self._refresh_preview()
            self._refresh_header()
        finally:
            self._busy = False
            self._apply_deferred_changes()

    def _apply_deferred_changes(self) -> None:
        """把保存期间暂存的表单/提示词修改写回会话，避免静默丢失。"""
        session = self.session
        if session is None or self._closed or self.root.is_deleted:
            self._deferred_data = None
            self._deferred_prompt = None
            return
        changed = False
        if self._deferred_data is not None and session.is_json5:
            data = self._deferred_data
            self._deferred_data = None
            try:
                session.set_data(data)
                changed = True
            except Exception as exc:  # noqa: BLE001 —— 保留原数据并提示
                ui.notify(
                    f"保存期间的修改未能写回：{exc}",
                    type="negative",
                    multi_line=True,
                    close_button=True,
                )
        if self._deferred_prompt is not None:
            text = self._deferred_prompt
            self._deferred_prompt = None
            result = session.set_text(text)
            if result.ok:
                changed = True
            else:
                ui.notify(
                    f"保存期间的提示词修改未能写回：{result.message}",
                    type="negative",
                    multi_line=True,
                    close_button=True,
                )
        if changed:
            # 暂存数据是新的深拷贝，必须重建表单让控件重新绑定新对象；
            # 只刷新预览会让旧控件继续修改已废弃的旧数据。
            self._render_session()

    async def _on_reload_clicked(self) -> None:
        """丢弃未保存修改并重新读取磁盘内容。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        self._busy = True
        try:
            if not await self._confirm_discard("重新加载"):
                return
            try:
                await asyncio.to_thread(session.reload)
            except Exception as exc:  # noqa: BLE001
                ui.notify(f"重新加载失败：{exc}", type="negative", multi_line=True, close_button=True)
                return
            self._refresh_tree()
            self._render_session()
            ui.notify("已重新加载磁盘上的最新内容。", type="info", close_button=True)
        finally:
            self._busy = False
            self._deferred_data = None
            self._deferred_prompt = None

    async def _on_delete_clicked(self) -> None:
        """删除当前文件（核心会先备份），随后清空编辑区并刷新目录树。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        if not session.exists:
            ui.notify("文件不存在，无需删除。", type="info", close_button=True)
            return
        self._busy = True
        try:
            message = (
                f"确定要删除 {session.display_path} 吗？\n"
                "删除前会先备份到 .config_editor_backups/ 目录，文件本身会从工作区移除。"
            )
            if self._has_unsaved():
                message += "\n当前未保存的修改也会丢失。"
            confirmed = await self._confirm(
                "删除文件",
                message,
                ok_text="删除",
            )
            if not confirmed:
                return
            try:
                backup = await asyncio.to_thread(session.delete_file)
            except Exception as exc:  # noqa: BLE001
                ui.notify(f"删除失败：{exc}", type="negative", multi_line=True, close_button=True)
                return
            self.session = None
            self._deferred_data = None
            self._deferred_prompt = None
            self.tree.select(None)
            self._refresh_tree()
            self._render_session()
            if backup is None:
                ui.notify("文件已不存在。", type="info", close_button=True)
            else:
                ui.notify(
                    f"已删除文件，备份：{self._display_backup(backup)}",
                    type="positive",
                    multi_line=True,
                    close_button=True,
                )
        finally:
            self._busy = False

    async def _on_create_clicked(self) -> None:
        """打开新建配置目录对话框；有未保存草稿时先确认放弃或取消。"""
        if self._closed or self._busy or not self.allow_create:
            return
        if not await self._confirm_discard("新建配置目录"):
            return
        session = self.session
        if session is not None and self._has_unsaved():
            if self._source_draft_dirty() and not self.source_dialog.is_deleted:
                self.source_dialog.close()
            if session.dirty or self._deferred_data is not None or self._deferred_prompt is not None:
                self._busy = True
                try:
                    try:
                        await asyncio.to_thread(session.reload)
                    except Exception as exc:  # noqa: BLE001
                        ui.notify(
                            f"放弃未保存修改失败：{exc}",
                            type="negative",
                            multi_line=True,
                            close_button=True,
                        )
                        return
                    self._deferred_data = None
                    self._deferred_prompt = None
                    self._render_session()
                finally:
                    self._busy = False
        if self._closed or self.create_dialog is None:
            return
        self.create_dialog.open(self.workspace.corpus_types)

    async def _on_create_submit(self) -> None:
        """执行新建配置目录（在后台线程准备临时目录并原子发布）。"""
        if (
            self._closed
            or self._busy
            or self.create_dialog is None
            or not self.allow_create
        ):
            return
        name, language, source = self.create_dialog.values
        self.create_dialog.set_error("")
        self._busy = True
        try:
            try:
                path = await asyncio.to_thread(
                    self.workspace.create_profile,
                    name,
                    language=language,
                    source=source,
                )
            except Exception as exc:  # noqa: BLE001 —— 名称/语言/发布冲突都提示
                message = str(exc).strip() or exc.__class__.__name__
                self.create_dialog.set_error(message)
                ui.notify(
                    f"新建配置目录失败：{message}",
                    type="negative",
                    multi_line=True,
                    close_button=True,
                )
                return
            canonical = path.name
            if canonical not in self.corpus_types:
                self.corpus_types = tuple(sorted((*self.corpus_types, canonical)))
            self.create_dialog.close()
            self._refresh_tree()
            try:
                ready, warnings = self.workspace.profile_readiness(canonical)
            except Exception as exc:  # noqa: BLE001
                ready, warnings = False, (str(exc),)
            if ready:
                ui.notify(
                    f"已创建配置目录：config_files/{canonical}",
                    type="positive",
                    multi_line=True,
                    close_button=True,
                )
            else:
                detail = "\n".join(f"- {item}" for item in warnings)
                ui.notify(
                    f"已创建配置目录：config_files/{canonical}\n"
                    f"当前配置尚未就绪：\n{detail}",
                    type="warning",
                    multi_line=True,
                    close_button=True,
                )
        finally:
            self._busy = False

    async def _on_close_clicked(self) -> None:
        """二次确认后关闭服务；不依赖 ``window.close()``。"""
        if self._closed or self._busy:
            return
        session = self.session
        message = "确定要关闭编辑器吗？关闭后服务会停止。"
        if session is not None and self._has_unsaved():
            message = (
                f"{session.display_path} 有未保存的修改，关闭后这些修改会丢失。\n"
                "确定要关闭编辑器吗？"
            )
        other_pages = [page for page in list(_OPEN_PAGES) if page is not self]
        other_dirty = [page for page in other_pages if page._has_unsaved(include_busy=True)]
        dirty_before = {id(page) for page in other_dirty}
        if other_dirty:
            message += f"\n另有 {len(other_dirty)} 个标签页有未保存的修改，关闭后也会丢失。"
        self._busy = True
        try:
            if not await self._confirm("关闭编辑器", message, ok_text="关闭"):
                return
            # 确认期间可能新开标签页或新增修改；每次重新读取 _OPEN_PAGES。
            while True:
                current_other = [
                    page for page in list(_OPEN_PAGES) if page is not self
                ]
                newly_dirty = [
                    page
                    for page in current_other
                    if id(page) not in dirty_before
                    and page._has_unsaved(include_busy=True)
                ]
                if not newly_dirty:
                    break
                if not await self._confirm(
                    "仍有未保存修改",
                    "其他标签页在确认期间新增了未保存的修改。仍然关闭吗？",
                    ok_text="仍然关闭",
                ):
                    return
                dirty_before.update(id(page) for page in current_other)
            self._closed = True
            self._show_closed_message()
            # 留一点时间把提示推给浏览器，再让服务退出。用事件循环定时器而不是
            # await sleep：即使用户马上关掉标签页、当前请求任务被取消，服务仍会退出。
            from nicegui import app

            asyncio.get_running_loop().call_later(1.5, app.shutdown)
        finally:
            self._busy = False

    # ------------------------------------------------------------------ 辅助

    def _show_closed_message(self) -> None:
        """清空页面并显示“编辑器已关闭”提示。"""
        _OPEN_PAGES.discard(self)
        if not self.source_dialog.is_deleted:
            self.source_dialog.close()
        self.root.clear()
        with self.root, ui.card().classes("full-width q-pa-lg ce-dialog-card").props("flat bordered"):
            ui.label(CLOSED_MESSAGE).classes("text-h6 text-weight-medium")
            ui.label("服务已停止；如需继续编辑，请重新运行 python -m config_editor。").classes(
                "text-body2 text-grey-7"
            )

    async def _confirm_discard(self, action: str) -> bool:
        """有未保存修改时询问是否放弃；没有修改直接放行。"""
        session = self.session
        if session is None:
            return True
        if not self._has_unsaved():
            return True
        return await self._confirm(
            "放弃未保存的修改",
            f"{session.display_path} 有未保存的修改，{action}会丢失这些修改。\n确定要继续吗？",
            ok_text="放弃修改",
        )

    async def _confirm(
        self,
        title: str,
        message: str,
        *,
        ok_text: str = "确定",
        cancel_text: str = "取消",
    ) -> bool:
        """打开二次确认对话框并等待结果。"""
        self.confirm_title.set_text(title)
        self.confirm_message.set_text(message)
        self.confirm_ok.set_text(ok_text)
        self.confirm_cancel.set_text(cancel_text)
        result: Any = await self.confirm_dialog
        return bool(result)

    def _source_draft_dirty(self) -> bool:
        """源码对话框已打开且内容与当前会话不同，视为有未保存草稿。"""
        if self.session is None:
            return False
        dialog = getattr(self, "source_dialog", None)
        if dialog is None or not dialog.value:
            return False
        return (self.source_editor.value or "") != self.session.text

    def _has_unsaved(self, *, include_busy: bool = False) -> bool:
        """当前页面是否存在任何未落盘的工作（含保存期间的暂存修改）。

        ``include_busy=True`` 用于检查其他标签页：正在保存也算未完成工作。
        """
        if include_busy and self._busy:
            return True
        if self.session is None:
            return False
        return (
            self.session.dirty
            or self._source_draft_dirty()
            or self._deferred_data is not None
            or self._deferred_prompt is not None
        )

    def _display_backup(self, backup: Path) -> str:
        """备份路径的展示形式：相对工作区根目录、正斜杠。"""
        try:
            return backup.relative_to(self.workspace.root).as_posix()
        except ValueError:
            return backup.as_posix()
