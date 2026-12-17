# encoding: utf8
"""配置编辑器的事件回调：表单修改、源码对话框、保存/重载/删除、新建与关闭。"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

from nicegui import ui
from nicegui.events import ValueChangeEventArguments

from config_editor.session import EditorSession
from config_editor.types import FileKey
from config_editor.ui.editor_view import (
    CLOSED_MESSAGE,
    SOURCE_WARNING,
    _OPEN_PAGES,
)


class EditorActionsMixin:
    """按钮、目录树与对话框的事件处理及未保存修改确认。"""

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
        self.source_editor.set_value(self.session.text)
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
        source_error = getattr(self.create_dialog, "source_error", "")
        if source_error:
            self.create_dialog.set_error(source_error)
            ui.notify(
                f"新建配置目录失败：{source_error}",
                type="negative",
                multi_line=True,
                close_button=True,
            )
            return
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
