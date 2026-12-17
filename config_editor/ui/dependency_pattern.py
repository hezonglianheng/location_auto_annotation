# encoding: utf8
"""``dependency_rules.json5`` 表单中 ``pattern`` 节点列表的渲染。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from config_editor.ui.dependency_model import (
    ANCHOR_ID,
    ATTR_KEYS,
    ATTR_OPTIONS,
    _add_node,
    _delete_node,
    _move_node,
    _node_ids,
    _rename_node,
    _write_relation,
    _writable_attrs,
)
from config_editor.ui.forms_common import (
    REL_OPS,
    attr_shape,
    attr_values,
    card,
    choice_select,
    notice,
    notify,
    read_rows,
    row_box,
    set_attr_values,
    small_button,
    tags_select,
    text_input,
    title_label,
    type_name,
)


def _render_pattern(
    box: Any,
    variant: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染 ``pattern`` 节点列表。"""
    title_label(box, "pattern（依赖模式）")
    pattern, error = read_rows(variant, "pattern")
    if error:
        notice(box, error, "error")
        return
    if not pattern:
        notice(box, "pattern 不能为空；点「添加节点」会先补上 anchor。", "error")
    for index in range(len(pattern)):
        _render_node(box, variant, pattern, index, on_change, rebuild)
    small_button(
        box,
        "添加节点",
        lambda: _add_node(variant, on_change, rebuild),
        icon="add",
    )


def _render_node(
    box: Any,
    variant: dict,
    pattern: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染一个 pattern 节点。"""
    node = pattern[index]
    if not isinstance(node, dict):
        node_box = card(box)
        notice(
            node_box,
            f"pattern[{index}] 不是对象（实际是 {type_name(node)}），表单无法编辑其字段。",
            "error",
        )
        _render_node_actions(node_box, variant, pattern, index, on_change, rebuild)
        return

    raw_id = node.get("RIGHT_ID")
    node_id = raw_id if isinstance(raw_id, str) else ""
    is_anchor = node_id == ANCHOR_ID
    locked = index == 0 or is_anchor

    node_box = card(box)
    head = row_box(node_box)
    title_label(head, f"节点 #{index + 1}")

    if is_anchor:
        notice(head, f"RIGHT_ID：{ANCHOR_ID}（固定：不可改名、移动或删除）", "info")
    else:
        pending = {"value": node_id}
        text_input(
            head,
            "RIGHT_ID（节点名；改名后点「重命名」生效）",
            node_id,
            lambda value: pending.__setitem__("value", value),
        )
        small_button(
            head,
            "重命名",
            lambda: _rename_node(
                variant, pattern, index, pending["value"], on_change, rebuild
            ),
            icon="drive_file_rename_outline",
        )
        if not node_id:
            notice(node_box, "该节点缺少 RIGHT_ID；保存校验会失败。", "error")

    if index == 0:
        notice(node_box, "首节点只写 RIGHT_ID 与 RIGHT_ATTRS（spaCy 的要求）。", "info")
        if "LEFT_ID" in node or "REL_OP" in node:
            notice(
                node_box,
                "当前首节点带 LEFT_ID/REL_OP，spaCy 编译会失败；请在源码预览中修正。",
                "error",
            )
    else:
        relation = row_box(node_box)
        previous_ids = _node_ids(pattern[:index])
        raw_left = node.get("LEFT_ID")
        left_value = raw_left if isinstance(raw_left, str) and raw_left else None
        choice_select(
            relation,
            "LEFT_ID（只能引用前面已定义的节点）",
            left_value,
            previous_ids,
            lambda value: _write_relation(node, "LEFT_ID", value, on_change),
        )
        raw_rel = node.get("REL_OP")
        rel_value = raw_rel if isinstance(raw_rel, str) and raw_rel else None
        choice_select(
            relation,
            "REL_OP（左右节点的关系）",
            rel_value,
            REL_OPS,
            lambda value: _write_relation(node, "REL_OP", value, on_change),
        )
        if left_value is None:
            notice(node_box, "LEFT_ID 必填；请选择前面已定义的节点。", "error")
        elif left_value not in previous_ids:
            notice(
                node_box,
                f"LEFT_ID={left_value} 没有在它之前定义；保存或编译时会失败。",
                "error",
            )
        if rel_value is None:
            notice(node_box, "REL_OP 必填。", "error")
        elif rel_value not in REL_OPS:
            notice(node_box, f"REL_OP={rel_value} 不在已知算子表中。", "warn")

    _render_attrs(node_box, node, on_change)
    _render_node_actions(node_box, variant, pattern, index, on_change, rebuild)
    if locked:
        notice(
            node_box,
            "首节点与 anchor 节点不提供移动/删除。",
            "info",
        )


def _render_attrs(box: Any, node: dict, on_change: Callable[[], None]) -> None:
    """渲染 ``RIGHT_ATTRS`` 的 POS/DEP/TAG 三个多选；其他键原样保留。"""
    attrs = node.get("RIGHT_ATTRS")
    if attrs is None:
        view: dict = {}
        notice(box, "RIGHT_ATTRS 未写（等价于空对象）。", "info")
    elif not isinstance(attrs, dict):
        notice(
            box,
            f"RIGHT_ATTRS 不是对象（实际是 {type_name(attrs)}），表单无法编辑。",
            "error",
        )
        return
    else:
        view = attrs

    attr_row = row_box(box)

    def write(key: str, values: list[str]) -> None:
        target = _writable_attrs(node)
        if target is None:
            notify("RIGHT_ATTRS 不是对象，无法写入。", "negative")
            return
        set_attr_values(target, key, values)
        on_change()

    for key in ATTR_KEYS:
        tags_select(
            attr_row,
            f"{key}（留空＝不约束）",
            attr_values(view, key),
            ATTR_OPTIONS[key],
            lambda values, attr_key=key: write(attr_key, values),
        )
        shape = attr_shape(view, key)
        if shape not in ("missing", "single", "IN"):
            notice(
                box,
                f"{key} 当前是 {shape} 写法；一旦在表单里改动，会被改写成单值或 IN 集合。",
                "warn",
            )

    others = sorted(set(view) - set(ATTR_KEYS))
    if others:
        preview = "；".join(f"{key}={view[key]!r}" for key in others)
        notice(box, f"其他键（表单不编辑，原样保留）：{preview}", "info")


def _render_node_actions(
    box: Any,
    variant: dict,
    pattern: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染节点的上移/下移/删除按钮。"""
    node = pattern[index]
    is_anchor = isinstance(node, dict) and node.get("RIGHT_ID") == ANCHOR_ID
    locked = index == 0 or is_anchor
    actions = row_box(box)
    small_button(
        actions,
        "上移",
        lambda: _move_node(variant, pattern, index, -1, on_change, rebuild),
        icon="arrow_upward",
        disabled=locked or index <= 0,
    )
    small_button(
        actions,
        "下移",
        lambda: _move_node(variant, pattern, index, 1, on_change, rebuild),
        icon="arrow_downward",
        disabled=locked or index >= len(pattern) - 1,
    )
    small_button(
        actions,
        "删除",
        lambda: _delete_node(variant, pattern, index, on_change, rebuild),
        icon="delete",
        color="negative",
        disabled=locked,
    )
