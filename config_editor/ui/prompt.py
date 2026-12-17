# encoding: utf8
"""提示词文件（``extractable.txt``）的编辑区：固定说明 + 大文本框。

提取阶段会把这里的正文拼进 LLM 筛选的提示词；正文为空时提取阶段会跳过 LLM 筛选，
因此这里只做说明，不强制要求填写。
"""

from __future__ import annotations

from collections.abc import Callable

from nicegui import ui

PROMPT_HINT = (
    "在该提示词中，请提供您对于希望筛选获得的句子的要求。"
    "基础的语法正确、语义正确的要求已经在程序中提供，您可以在这里输入额外的要求。"
)
"""必须原样展示给用户的提示语。"""

EMPTY_NOTE = "正文为空时，提取阶段会跳过 LLM 筛选。"
"""正文为空时的后果说明。"""


def render_prompt(container: ui.element, text: str, on_change: Callable[[], None]) -> ui.textarea:
    """在 ``container`` 内绘制提示词编辑区，返回文本框。

    Args:
        container: 承载控件的容器（``ui.column`` 等）。
        text: 当前提示词正文。
        on_change: 文本变化后的回调（无参数）。

    Returns:
        ui.textarea: 文本框；调用方通过 ``.value`` 读取最新正文。
    """
    with container:
        ui.label("筛选提示词").classes("text-subtitle1 text-weight-medium ce-section-title")
        ui.label(PROMPT_HINT).classes("text-body2 ce-help-text ce-prompt-hint")
        ui.label(EMPTY_NOTE).classes("text-body2 text-grey-7 ce-help-text ce-prompt-hint")
        textarea = ui.textarea(value=text, on_change=lambda _event: on_change())
        textarea.props("outlined dense rows=20")
        textarea.classes("full-width ce-prompt-area")
    return textarea
