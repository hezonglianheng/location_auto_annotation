# encoding: utf8
"""左侧“配置文件”栏底部的新建配置目录对话框。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from nicegui import ui

__all__ = ["CreateProfileDialog"]

BLANK_SOURCE_KEY = ""
"""来源下拉里“空白模板”的内部值。"""


class CreateProfileDialog:
    """新建配置目录表单：目录名、语言、复制来源（可选空白模板）。"""

    def __init__(
        self,
        on_submit: Callable[[], Awaitable[None]],
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        self._on_cancel = on_cancel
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
                value="cmn",
            ).classes("full-width").props("outlined dense")
            self.source_select = ui.select(
                {BLANK_SOURCE_KEY: "空白模板（未填写锚点/业务规则）"},
                label="复制来源",
                value=BLANK_SOURCE_KEY,
            ).classes("full-width").props("outlined dense")
            self.error_label = ui.label("").classes("text-negative text-body2")
            self.error_label.style("white-space: pre-line;")
            self.error_label.set_visibility(False)
            with ui.row().classes("full-width justify-end q-gutter-sm"):
                cancel_button = ui.button("取消", on_click=self._handle_cancel)
                cancel_button.props("flat")
                self.create_button = ui.button("创建配置目录", on_click=on_submit)
                self.create_button.props("unelevated no-caps")

    @property
    def values(self) -> tuple[str, str, str | None]:
        name = (self.name_input.value or "").strip()
        language = (self.language_input.value or "").strip()
        source_raw = self.source_select.value
        source = None if source_raw in (None, BLANK_SOURCE_KEY) else str(source_raw)
        return name, language, source

    def open(self, existing_profiles: tuple[str, ...] | list[str]) -> None:
        options: dict[str, str] = {BLANK_SOURCE_KEY: "空白模板（未填写锚点/业务规则）"}
        for profile in existing_profiles:
            options[str(profile)] = f"复制自 {profile}"
        self.source_select.set_options(options, value=BLANK_SOURCE_KEY)
        self.name_input.set_value("")
        self.language_input.set_value("cmn")
        self.set_error("")
        self.dialog.open()

    def close(self) -> None:
        self.dialog.close()

    def set_error(self, message: str) -> None:
        self.error_label.set_text(message)
        self.error_label.set_visibility(bool(message))

    def _handle_cancel(self) -> None:
        self.close()
        if self._on_cancel is not None:
            self._on_cancel()
