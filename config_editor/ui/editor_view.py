# encoding: utf8
"""配置编辑器主页面的装配、目录树、状态栏、主题与文档链接、表单渲染。

原 ``editor`` 模块保留公开类 :class:`EditorPage` 与常量；本模块提供页面绘制与
刷新相关的 mixin 和共享常量，供事件/保存逻辑所在的 ``editor_actions`` 复用。
"""

from __future__ import annotations

import importlib
import json
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nicegui import ui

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

_OPEN_PAGES: weakref.WeakSet[Any] = weakref.WeakSet()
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


class EditorViewMixin:
    """页面装配、目录树、状态栏、文档链接、主题与表单区渲染。"""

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

        self.create_dialog = CreateProfileDialog(
            on_submit=self._on_create_submit,
            workspace=self.workspace,
        )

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
                self.confirm_ok.props("unelevated no-caps")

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
