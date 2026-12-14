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
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nicegui import ui
from nicegui.events import ValueChangeEventArguments

from config_editor.repository import Workspace
from config_editor.session import EditorSession
from config_editor.types import MODULES, FileEntry, FileKey

EDITOR_HEIGHT = "height: 60vh; min-height: 20rem;"
"""源码编辑框的高度；窄屏时仍保留最小高度。"""

MISSING_SUFFIX = "（缺失/可新建）"
"""缺失文件在目录树中的标注。"""

UNSUPPORTED_LABEL = "本期暂不支持编辑"
"""没有可编辑文件的模块（如 annotate）在目录树中的占位说明。"""

CLOSED_MESSAGE = "编辑器已关闭，可以关闭此浏览器标签页"
"""关闭服务后留给用户的提示。"""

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
) -> ui.textarea | None:
    """按文件类型在 ``container`` 内绘制表单。

    Args:
        container: 承载控件的容器（``ui.column`` 等）。
        session: 当前文件的编辑会话。
        on_change: 表单修改后的回调（无参数）。

    Returns:
        ui.textarea | None: 提示词文件返回文本框，其它类型返回 ``None``。
    """
    if session.parse_error is not None:
        _render_message(
            container,
            "当前文件不是有效的 JSON5，表单不可用。",
            session.parse_error,
            "请点击右侧“编辑源码/注释”修复后再使用表单。",
        )
        return None
    kind = session.key.kind
    if kind == "prompt":
        from config_editor.ui.prompt import render_prompt

        return render_prompt(container, session.text, on_change)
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
        renderer(container, session.data, on_change)
    except ImportError as exc:
        _render_message(container, "表单渲染器不可用。", str(exc), "可先使用“编辑源码/注释”直接修改。")
    except Exception as exc:  # noqa: BLE001 —— 渲染器出错不能拖垮整个页面
        _render_message(container, "表单渲染失败。", str(exc), "可先使用“编辑源码/注释”直接修改。")
    return None


class EditorPage:
    """一个浏览器标签页的界面与状态。"""

    def __init__(self, workspace: Workspace, corpus_types: tuple[str, ...]) -> None:
        self.workspace = workspace
        # 兼容旧别名；目录树与 FileKey 一律使用规范配置目录名。
        self.corpus_types = tuple(
            workspace.canonical_corpus_type(name) for name in corpus_types
        )
        self.session: EditorSession | None = None
        self.prompt_textarea: ui.textarea | None = None
        self._node_keys: dict[str, FileKey] = {}
        self._busy = False
        self._closed = False
        self._deferred_data: Any = None
        self._deferred_prompt: str | None = None
        _OPEN_PAGES.add(self)

    # ------------------------------------------------------------------ 构建

    def build(self) -> None:
        """绘制整页；由 ``@ui.page`` 的页面函数调用。"""
        with ui.column().classes("full-width q-gutter-md") as self.root:
            with ui.row().classes("full-width items-center justify-between bg-primary text-white q-px-md q-py-sm"):
                ui.label("配置编辑器").classes("text-h6 text-weight-medium")
                self.close_button = ui.button("关闭编辑器", on_click=self._on_close_clicked)
                self.close_button.props("flat color=white")
            with ui.row().classes("full-width items-start"):
                with ui.column().classes("col-12 col-md-4 col-lg-3"):
                    self._build_tree_card()
                with ui.column().classes("col-12 col-md-8 col-lg-9 q-gutter-md"):
                    self._build_status_card()
                    self._build_body()
        self._build_source_dialog()
        self._build_confirm_dialog()
        self._render_session()

    def _build_tree_card(self) -> None:
        """左侧目录树：语料类型 → 模块 → 文件。"""
        with ui.card().classes("full-width"):
            ui.label("配置文件").classes("text-subtitle1 text-weight-medium")
            self.tree = ui.tree(self._build_nodes(), on_select=self._on_tree_select)
            self.tree.expand()

    def _build_status_card(self) -> None:
        """右侧顶部：当前文件路径、存在状态、未保存标记与操作按钮。"""
        with ui.card().classes("full-width"):
            with ui.row().classes("full-width items-center q-gutter-sm"):
                self.path_label = ui.label("未选择文件").classes("text-subtitle1 text-weight-medium")
                self.exists_badge = ui.badge("已存在", color="positive")
                self.missing_badge = ui.badge("缺失/可新建", color="warning")
                self.dirty_badge = ui.badge("未保存修改", color="negative")
            with ui.row().classes("full-width items-center q-gutter-sm"):
                self.save_button = ui.button("保存", on_click=self._on_save_clicked)
                self.reload_button = ui.button("重新加载", on_click=self._on_reload_clicked)
                self.reload_button.props("flat")
                self.delete_button = ui.button("删除文件", on_click=self._on_delete_clicked)
                self.delete_button.props("flat color=negative")

    def _build_body(self) -> None:
        """右侧主体：表单编辑区 + 只读源码预览区（窄屏上下堆叠）。"""
        with ui.row().classes("full-width items-start"):
            with ui.column().classes("col-12 col-lg-6"), ui.card().classes("full-width"):
                ui.label("表单编辑").classes("text-subtitle1 text-weight-medium")
                self.form_container = ui.column().classes("full-width")
            with ui.column().classes("col-12 col-lg-6"), ui.card().classes("full-width"):
                with ui.row().classes("full-width items-center justify-between q-gutter-sm"):
                    ui.label("源码预览（只读）").classes("text-subtitle1 text-weight-medium")
                    self.source_button = ui.button("编辑源码/注释", on_click=self._on_source_clicked)
                    self.source_button.props("flat")
                self.preview = ui.codemirror(value="", language="json", theme="basicLight")
                self.preview.classes("full-width").style(EDITOR_HEIGHT)
                self.preview.disable()

    def _build_source_dialog(self) -> None:
        """可编辑的源码对话框；与只读预览是两个独立控件。"""
        with ui.dialog() as self.source_dialog, ui.card().classes("full-width"):
            self.source_title = ui.label("编辑源码 / 注释").classes("text-subtitle1 text-weight-medium")
            ui.label("这里编辑的是最终保存到磁盘的文本；// 与 /* */ 注释会被保留。").classes(
                "text-body2 text-grey-7"
            )
            self.source_editor = ui.codemirror(value="", language="json", theme="basicLight")
            self.source_editor.classes("full-width").style(EDITOR_HEIGHT)
            self.source_error = ui.label("").classes("text-negative text-body2")
            self.source_error.style("white-space: pre-line;")
            self.source_error.set_visibility(False)
            with ui.row().classes("full-width justify-end q-gutter-sm"):
                cancel_button = ui.button("取消", on_click=self._on_source_cancel)
                cancel_button.props("flat")
                ui.button("应用", on_click=self._on_source_apply)

    def _build_confirm_dialog(self) -> None:
        """二次确认对话框；整页复用同一个实例。"""
        with ui.dialog() as self.confirm_dialog, ui.card().classes("full-width"):
            self.confirm_title = ui.label("").classes("text-subtitle1 text-weight-medium")
            self.confirm_message = ui.label("").classes("text-body2")
            self.confirm_message.style("white-space: pre-line;")
            with ui.row().classes("full-width justify-end q-gutter-sm"):
                self.confirm_cancel = ui.button("取消", on_click=lambda: self.confirm_dialog.submit(False))
                self.confirm_cancel.props("flat")
                self.confirm_ok = ui.button("确定", on_click=lambda: self.confirm_dialog.submit(True))
                self.confirm_ok.props("color=negative")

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
            return
        self.path_label.set_text(session.display_path)
        self.exists_badge.set_visibility(session.exists)
        self.missing_badge.set_visibility(not session.exists)
        self.dirty_badge.set_visibility(session.dirty)
        self.save_button.set_enabled(True)
        self.reload_button.set_enabled(True)
        self.delete_button.set_enabled(session.exists)
        self.source_button.set_enabled(True)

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
            on_change = self._on_prompt_change if session.key.kind == "prompt" else self._on_form_change
            self.prompt_textarea = render_form(self.form_container, session, on_change)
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

    # ------------------------------------------------------------------ 源码对话框

    def _on_source_clicked(self) -> None:
        """打开源码对话框，初始内容为当前 ``session.text``。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        self.source_title.set_text(f"编辑源码 / 注释：{session.display_path}")
        self.source_editor.set_language("json" if session.is_json5 else None)
        self.source_editor.set_value(session.text)
        self.source_error.set_text("")
        self.source_error.set_visibility(False)
        self.source_dialog.open()

    def _on_source_apply(self) -> None:
        """应用源码修改；解析失败时保留对话框并显示错误。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        result = session.set_text(self.source_editor.value or "")
        if not result.ok:
            self.source_error.set_text(result.message)
            self.source_error.set_visibility(True)
            ui.notify(f"源码无法应用：{result.message}", type="negative", multi_line=True, close_button=True)
            return
        self.source_error.set_text("")
        self.source_error.set_visibility(False)
        self.source_dialog.close()
        self._refresh_preview()
        self._render_session()
        ui.notify("已应用源码修改；点“保存”后才会写盘。", type="info", close_button=True)

    def _on_source_cancel(self) -> None:
        """放弃源码对话框中的修改。"""
        self.source_dialog.close()

    # ------------------------------------------------------------------ 顶部按钮

    async def _on_save_clicked(self) -> None:
        """保存当前文件；保存前由核心做完整校验。"""
        session = self.session
        if session is None or self._closed or self._busy:
            return
        self._busy = True
        try:
            try:
                result = await asyncio.to_thread(session.save)
            except Exception as exc:  # noqa: BLE001 —— 校验器异常也要提示用户
                ui.notify(f"保存失败：{exc}", type="negative", multi_line=True, close_button=True)
                return
            if not result.ok:
                ui.notify(f"保存失败：{result.message}", type="negative", multi_line=True, close_button=True)
                return
            message = result.message or "已保存。"
            if result.validation is not None and result.validation.message:
                message = f"{message}\n{result.validation.message}"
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
        with self.root, ui.card().classes("full-width q-pa-lg"):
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
