# encoding: utf8
"""左侧“配置文件”栏底部的新建配置目录对话框。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from nicegui import ui

from utils.corpus.corpus_metadata import load_profile_metadata

__all__ = ["CreateProfileDialog"]

BLANK_SOURCE_KEY = ""
"""来源下拉里“空白模板”的内部值。"""

DEFAULT_LANGUAGE = "cmn"
"""空白模板与来源同步失败时的默认语言。"""


class CreateProfileDialog:
    """新建配置目录表单：目录名、语言、复制来源（可选空白模板）。

    选择复制来源时会读取来源 ``config.json5`` 的语言并同步到语言输入框；切换来源
    会重新同步，切回空白模板恢复默认 ``cmn``。手动修改语言后视为显式覆盖：之后
    选择/切换来源仍会校验来源元数据，但保留手动语言；切回空白模板仍恢复默认值。
    """

    def __init__(
        self,
        on_submit: Callable[[], Awaitable[None]],
        on_cancel: Callable[[], None] | None = None,
        *,
        workspace: object | None = None,
        root: str | Path | None = None,
    ) -> None:
        self._on_cancel = on_cancel
        if root is not None:
            self._root: Path | None = Path(root)
        elif workspace is not None and getattr(workspace, "root", None) is not None:
            self._root = Path(workspace.root)
        else:
            self._root = None
        self._resetting = False
        self._syncing_language = False
        self._auto_language = DEFAULT_LANGUAGE
        self._source_language = DEFAULT_LANGUAGE
        self._language_overridden = False
        self._source_error = ""
        with ui.dialog() as self.dialog, ui.card().classes(
            "full-width ce-create-dialog ce-dialog-card"
        ).props("flat bordered"):
            ui.label("新建配置目录").classes(
                "text-subtitle1 text-weight-medium ce-dialog-title"
            )
            ui.label(
                "目录名将成为新的配置标识（config_files/<目录名>）；"
                "可复制已有配置或创建未填写锚点/业务规则的空白模板。"
            ).classes("text-body2 text-grey-7 ce-help-text")
            self.name_input = ui.input(
                label="配置目录名（不能是旧别名、Windows 保留名或已存在目录）",
                value="",
            ).classes("full-width").props("outlined dense")
            self.language_input = ui.input(
                label="语言（如 cmn / eng / jpn，也接受 en、ja、zh-Hant 等写法）",
                value=DEFAULT_LANGUAGE,
                on_change=self._on_language_change,
            ).classes("full-width").props("outlined dense")
            self.language_hint = ui.label("").classes(
                "text-body2 text-grey-7 ce-help-text"
            )
            self.source_select = ui.select(
                {BLANK_SOURCE_KEY: "空白模板（未填写锚点/业务规则）"},
                label="复制来源",
                value=BLANK_SOURCE_KEY,
                on_change=self._on_source_change,
            ).classes("full-width").props("outlined dense")
            self.error_label = ui.label("").classes("text-negative text-body2")
            self.error_label.style("white-space: pre-line;")
            self.error_label.set_visibility(False)
            with ui.row().classes("full-width justify-end q-gutter-sm"):
                cancel_button = ui.button("取消", on_click=self._handle_cancel)
                cancel_button.props("flat")
                self.create_button = ui.button("创建配置目录", on_click=on_submit)
                self.create_button.props("unelevated no-caps")
        self._update_language_hint()

    @property
    def values(self) -> tuple[str, str, str | None]:
        name = (self.name_input.value or "").strip()
        language = (self.language_input.value or "").strip()
        source_raw = self.source_select.value
        source = None if source_raw in (None, BLANK_SOURCE_KEY) else str(source_raw)
        return name, language, source

    @property
    def source_error(self) -> str:
        """最近一次读取复制来源元数据失败时的错误；无错误为空串。"""
        return self._source_error

    def open(self, existing_profiles: tuple[str, ...] | list[str]) -> None:
        options: dict[str, str] = {BLANK_SOURCE_KEY: "空白模板（未填写锚点/业务规则）"}
        for profile in existing_profiles:
            options[str(profile)] = f"复制自 {profile}"
        self._resetting = True
        try:
            self.source_select.set_options(options, value=BLANK_SOURCE_KEY)
            self.name_input.set_value("")
            self.language_input.set_value(DEFAULT_LANGUAGE)
        finally:
            self._resetting = False
        self._auto_language = DEFAULT_LANGUAGE
        self._source_language = DEFAULT_LANGUAGE
        self._language_overridden = False
        self._source_error = ""
        self.set_error("")
        self._update_language_hint()
        self.dialog.open()

    def close(self) -> None:
        self.dialog.close()

    def set_error(self, message: str) -> None:
        self.error_label.set_text(message)
        self.error_label.set_visibility(bool(message))

    def _on_language_change(self, event: object) -> None:
        """手动编辑语言时标记显式覆盖；程序同步期间不处理。"""
        if self._resetting or self._syncing_language:
            return
        raw = getattr(event, "value", None)
        value = str(raw if raw is not None else "").strip()
        self._language_overridden = value != self._auto_language
        self._update_language_hint()

    def _set_auto_language(self, language: str) -> None:
        """程序同步来源语言，不把它当成用户手动覆盖。"""
        self._syncing_language = True
        try:
            self.language_input.set_value(language)
        finally:
            self._syncing_language = False
        self._auto_language = language
        self._language_overridden = False

    def _read_source_language(self, source: str) -> tuple[str | None, str | None]:
        """通过现有 metadata 解析读取来源配置的语言。"""
        if self._root is None:
            return None, "未提供项目根目录，无法读取来源 config.json5"
        try:
            metadata = load_profile_metadata(self._root, source)
        except Exception as exc:  # noqa: BLE001 —— 元数据损坏/缺失都转成界面提示
            return None, str(exc).strip() or exc.__class__.__name__
        language = (metadata.language_raw or metadata.language).strip()
        if not language:
            return None, "来源 config.json5 的 language 为空"
        return language, None

    def _on_source_change(self, event: object) -> None:
        """选择复制来源时同步语言；切回空白模板恢复默认 cmn。"""
        if self._resetting:
            return
        raw = getattr(event, "value", None)
        source = None if raw in (None, BLANK_SOURCE_KEY) else str(raw)
        if source is None:
            self._source_error = ""
            self._source_language = DEFAULT_LANGUAGE
            self._set_auto_language(DEFAULT_LANGUAGE)
            self.set_error("")
            self._update_language_hint()
            return
        language, error = self._read_source_language(source)
        if error is not None or language is None:
            self._source_error = f"复制源配置 {source} 的元数据无效：{error}"
            self.set_error(self._source_error)
            self._update_language_hint(source)
            return
        self._source_error = ""
        self._source_language = language
        if not self._language_overridden:
            self._set_auto_language(language)
        self.set_error("")
        self._update_language_hint(source)

    def _update_language_hint(self, source: str | None = None) -> None:
        if self._source_error:
            text = "来源配置无法读取；请修复来源 config.json5 或改选其他来源。"
        elif source is not None and self._language_overridden:
            text = (
                f"手动语言已覆盖自动同步（来源 {source} 的语言为 "
                f"{self._source_language}）。"
            )
        elif source is not None:
            text = f"已自动继承来源 {source} 的语言：{self._auto_language}。"
        elif self._language_overridden:
            text = (
                f"手动指定语言；选择复制来源不会覆盖它，切回空白模板会恢复默认 "
                f"{DEFAULT_LANGUAGE}。"
            )
        else:
            text = (
                f"默认语言 {DEFAULT_LANGUAGE}；选择复制来源时会自动继承来源 "
                "config.json5 的语言，手动修改语言可显式覆盖。"
            )
        self.language_hint.set_text(text)

    def _handle_cancel(self) -> None:
        self.close()
        if self._on_cancel is not None:
            self._on_cancel()
