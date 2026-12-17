# encoding: utf8
"""``judge_table.csv`` 的矩阵编辑视图。

- 行/列标签来自 CSV 自身表头与行首；对角线只读并显示自动结论；
- 编辑一格只更新该格原文，对侧当前值仅提示、不静默改写；
- 选中行/列时联动高亮；冲突与结构问题在面板顶部和单元格内同时提示；
- 矩阵修改通过 ``EditorSession.set_csv_cell`` 同步更新 ``session.text``，因此
  编辑后立即点保存不会丢失最后一次修改。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from nicegui import ui

from config_editor.session import EditorSession
from config_editor.ui.forms_common import form_root

__all__ = ["render_csv_editor", "CELL_OPTIONS"]

CELL_OPTIONS: dict[str, str] = {
    "": "（留空）",
    "√": "√ 相同",
    "×": "× 不同",
    "○": "○ 交 LLM",
}


def _conflict_pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def render_csv_editor(
    container: Any,
    session: EditorSession,
    on_change: Callable[[], None],
) -> None:
    """在 ``container`` 内渲染判定表矩阵；``on_change`` 刷新预览与保存状态。"""
    state = getattr(container, "_config_editor_csv_state", None)
    if not isinstance(state, dict):
        state = {"row": None, "col": None}
        try:
            setattr(container, "_config_editor_csv_state", state)
        except Exception:  # noqa: BLE001
            pass
    root = form_root(container, "csv")

    def select_row(label: str) -> None:
        state["row"] = label
        state["col"] = label
        rebuild()

    def select_col(label: str) -> None:
        state["col"] = label
        state["row"] = label
        rebuild()

    def handle_cell_change(row_label: str, col_label: str, value: str) -> None:
        # 先同步修改会话文本，再做任何提示/重绘，保证紧接着的保存读到最新值。
        result = session.set_csv_cell(row_label, col_label, value)
        if not result.ok:
            ui.notify(result.message, type="negative", multi_line=True, close_button=True)
            return
        state["row"] = row_label
        state["col"] = col_label
        document = session.csv_document_or_raise()
        counterpart = document.counterpart(row_label, col_label)
        current = document.cell_value(row_label, col_label)
        if counterpart and current and counterpart[0] and current != counterpart[0]:
            ui.notify(
                f"对称冲突：{row_label}×{col_label} 为 {current}，"
                f"对侧 {col_label}×{row_label} 当前值为 {counterpart[0]}；"
                "未自动改写对侧，请显式修改对侧或保存时确认。",
                type="warning",
                multi_line=True,
                close_button=True,
            )
        on_change()
        rebuild()

    def rebuild() -> None:
        root.clear()
        with root:
            _render_matrix(
                root,
                session,
                state,
                on_change=on_change,
                on_cell_change=handle_cell_change,
                on_select_row=select_row,
                on_select_col=select_col,
                rebuild=rebuild,
            )

    rebuild()


def _render_matrix(
    root: Any,
    session: EditorSession,
    state: dict[str, Any],
    *,
    on_change: Callable[[], None],
    on_cell_change: Callable[[str, str, str], None],
    on_select_row: Callable[[str], None],
    on_select_col: Callable[[str], None],
    rebuild: Callable[[], None],
) -> None:
    document = session.csv_document_or_raise()
    ui.label("判定表矩阵（judge_table.csv）").classes("text-subtitle2 text-weight-medium ce-section-title")
    ui.label(
        "格子只写结论符号：√ 同义 / × 不同义 / ○ 交大模型；"
        "对角线自动生成且只读。编辑一侧不会自动改写对侧；"
        "源码视图保留注释、空格与原始排版。"
    ).classes("text-body2 text-grey-8 ce-help-text")
    ui.label(
        "行列联动：点击行标题或列标题可同时定位对应行/列；"
        "冲突时请显式编辑对侧，或在保存时明确确认保留。"
    ).classes("text-caption text-grey-7 ce-help-text")

    conflicts = document.conflicts()
    conflict_pairs = {
        _conflict_pair(item.label_a, item.label_b) for item in conflicts
    }
    warnings = document.warnings()
    if warnings:
        with ui.column().classes("w-full ce-warning-box q-gutter-xs"):
            ui.label(f"判定表提示（{len(warnings)} 条）：").classes(
                "text-subtitle2 text-warning"
            )
            for message in warnings[:30]:
                ui.label(message).classes("text-caption text-body2").style(
                    "white-space: pre-wrap; word-break: break-word;"
                )
            if len(warnings) > 30:
                ui.label(f"……还有 {len(warnings) - 30} 条提示，请查看源码或修正表格。").classes(
                    "text-caption text-grey-7"
                )
    else:
        ui.label("判定表解析无额外提示。").classes("text-caption text-positive")

    selected_row = state.get("row")
    selected_col = state.get("col")
    selection_parts: list[str] = []
    selection_parts.append(f"当前行：{selected_row or '（未选择）'}")
    selection_parts.append(f"当前列：{selected_col or '（未选择）'}")
    if selected_row and selected_col:
        counterpart = document.counterpart(selected_row, selected_col)
        if counterpart:
            selection_parts.append(
                f"对侧 {selected_col}×{selected_row} 当前值：{counterpart[0]}"
            )
        else:
            selection_parts.append("对侧当前为空（单侧填写合法）")
    ui.label("；".join(selection_parts)).classes("text-caption text-grey-8 ce-selection-info")

    if not document.column_labels or not document.row_labels:
        ui.label(
            "判定表目前没有可显示的行列标签；请先用“编辑源码/注释”补充表头（首行）与行首（首列）。"
        ).classes("text-body2 text-warning ce-empty-matrix")
        return

    with ui.element("div").classes("ce-matrix-scroll"):
        with ui.element("table").classes("ce-matrix"):
            with ui.element("thead"):
                with ui.element("tr"):
                    with ui.element("th").classes("ce-corner"):
                        ui.label("行 \\ 列").classes("text-caption text-grey-7")
                    for col_label, col_display in document.column_labels:
                        classes = "ce-col-header"
                        if selected_col == col_label or selected_row == col_label:
                            classes += " ce-selected"
                        with ui.element("th").classes(classes):
                            col_text = ui.label(col_display).classes(
                                "text-caption text-weight-medium ce-header-label"
                            )
                            col_text.on(
                                "click",
                                lambda _event=None, label=col_label: on_select_col(label),
                            )
                            col_text.tooltip(f"定位列：{col_display}")
            with ui.element("tbody"):
                for row_label, row_display in document.row_labels:
                    row_classes = "ce-data-row"
                    if selected_row == row_label:
                        row_classes += " ce-selected-row"
                    with ui.element("tr").classes(row_classes):
                        header_classes = "ce-row-header"
                        if selected_row == row_label or selected_col == row_label:
                            header_classes += " ce-selected"
                        with ui.element("th").classes(header_classes):
                            row_text = ui.label(row_display).classes(
                                "text-caption text-weight-medium ce-header-label"
                            )
                            row_text.on(
                                "click",
                                lambda _event=None, label=row_label: on_select_row(label),
                            )
                            row_text.tooltip(f"定位行：{row_display}")
                        for col_label, _col_display in document.column_labels:
                            _render_cell(
                                document=document,
                                row_label=row_label,
                                col_label=col_label,
                                selected_row=selected_row,
                                selected_col=selected_col,
                                conflict_pairs=conflict_pairs,
                                on_cell_change=on_cell_change,
                            )


def _render_cell(
    *,
    document: Any,
    row_label: str,
    col_label: str,
    selected_row: str | None,
    selected_col: str | None,
    conflict_pairs: set[tuple[str, str]],
    on_cell_change: Callable[[str, str, str], None],
) -> None:
    cell_classes = "ce-matrix-cell"
    if selected_row == row_label:
        cell_classes += " ce-selected-row"
    if selected_col == col_label:
        cell_classes += " ce-selected-col"
    if row_label == col_label:
        cell_classes += " ce-diagonal-cell"
        with ui.element("td").classes(cell_classes):
            symbol = document.diagonal_symbol(row_label)
            ui.label(symbol).classes("ce-diagonal").tooltip(
                "对角线由规则自动生成且只读（真实 schema 为 √，未判出 为 ○）"
            )
        return

    current = document.cell_value(row_label, col_label)
    is_conflict = _conflict_pair(row_label, col_label) in conflict_pairs
    if is_conflict:
        cell_classes += " ce-conflict-cell"
    with ui.element("td").classes(cell_classes):
        options = dict(CELL_OPTIONS)
        if current not in options:
            options[current] = current
        select = ui.select(
            options,
            value=current,
            on_change=lambda event, r=row_label, c=col_label: on_cell_change(
                r, c, "" if event.value is None else str(event.value)
            ),
        )
        select.props("dense outlined")
        select.classes("ce-cell-select ce-cell-input")
        select.tooltip(f"编辑 {row_label}×{col_label}（不会自动改写对侧）")
        counterpart = document.counterpart(row_label, col_label)
        if counterpart:
            conflict_text = f"对侧 {col_label}×{row_label}：{counterpart[0]}"
            if is_conflict:
                ui.label(f"冲突！{conflict_text}").classes(
                    "text-caption text-negative ce-counterpart-conflict"
                )
            elif selected_row == row_label or selected_col == col_label:
                ui.label(conflict_text + "（仅提示）").classes(
                    "text-caption text-grey-7 ce-counterpart-hint"
                )
