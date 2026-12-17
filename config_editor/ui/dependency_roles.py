# encoding: utf8
"""``dependency_rules.json5`` 表单中 ``roles`` 三行角色的渲染。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from config_editor.ui.dependency_model import (
    ROLE_NAMES,
    SPAN_MODES,
    _node_ids,
    _writable_role,
)
from config_editor.ui.forms_common import (
    DEP_TAGS,
    as_str_list,
    card,
    choice_select,
    notice,
    notify,
    row_box,
    tags_select,
    title_label,
    toggle,
    type_name,
)


def _render_roles(
    box: Any,
    variant: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染 figure/ground/event 三行角色。"""
    title_label(box, "roles（figure / ground / event）")
    roles = variant.get("roles")
    if roles is None:
        notice(box, "roles 缺失；保存校验会拒绝，修改任一角色字段会自动创建。", "error")
    elif not isinstance(roles, dict):
        notice(
            box,
            f"roles 不是对象（实际是 {type_name(roles)}），表单无法编辑。",
            "error",
        )
        return
    else:
        unknown = set(roles) - set(ROLE_NAMES)
        if unknown:
            notice(box, f"roles 含未知角色 {sorted(unknown)}；保存校验会拒绝。", "error")

    node_ids = _node_ids(variant.get("pattern"))
    for name in ROLE_NAMES:
        _render_role(box, variant, name, node_ids, on_change, rebuild)


def _render_role(
    box: Any,
    variant: dict,
    name: str,
    node_ids: list[str],
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染一行角色。"""
    roles = variant.get("roles")
    role = roles.get(name) if isinstance(roles, dict) else None
    declared = isinstance(role, dict)

    raw_node = role.get("node") if declared else None
    node_value = raw_node if isinstance(raw_node, str) and raw_node else None
    raw_required = role.get("required", True) if declared else False
    required = raw_required if isinstance(raw_required, bool) else True
    raw_span = role.get("span_mode", "head") if declared else "head"
    span_value = raw_span if isinstance(raw_span, str) and raw_span else "head"
    allow_values = as_str_list(role.get("allow_deps")) if declared else []
    role_box = card(box)
    head = row_box(role_box)
    title_label(head, name)

    def set_node(value: Any) -> None:
        target = _writable_role(variant, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        old = target.get("node")
        target["node"] = value
        if value is None:
            target["required"] = False
            target.pop("span_mode", None)
            target.pop("allow_deps", None)
        elif old is None:
            target["required"] = True
        rebuild()
        on_change()

    def set_required(value: bool) -> None:
        target = _writable_role(variant, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        target["required"] = bool(value)
        rebuild()
        on_change()

    def set_span(value: Any) -> None:
        target = _writable_role(variant, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        if value is None:
            notify("span_mode 不能为空。", "negative")
            return
        target["span_mode"] = value
        if value != "filtered_subtree":
            target.pop("allow_deps", None)
        rebuild()
        on_change()

    def set_allow(values: list[str]) -> None:
        target = _writable_role(variant, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        target["allow_deps"] = list(values)
        rebuild()
        on_change()

    choice_select(
        head,
        "node（角色对应的 pattern 节点）",
        node_value,
        node_ids,
        set_node,
        none_label="（无 / null）",
    )
    toggle(head, "required（必须出现）", required, set_required)

    if node_value is None:
        notice(role_box, "node 为 null：不写 span_mode / allow_deps，required 必须是 false。", "info")
    else:
        span_row = row_box(role_box)
        choice_select(span_row, "span_mode（取词范围）", span_value, SPAN_MODES, set_span)
        if span_value == "filtered_subtree":
            tags_select(
                span_row,
                "allow_deps（允许递归穿过的 dep）",
                allow_values,
                DEP_TAGS,
                set_allow,
            )
        if raw_span is not None and not isinstance(raw_span, str):
            notice(role_box, f"span_mode 不是字符串（实际是 {type_name(raw_span)}）。", "error")

    if declared:
        unknown = set(role) - {"node", "required", "span_mode", "allow_deps"}
        if unknown:
            notice(role_box, f"含未知字段 {sorted(unknown)}；保存校验会拒绝。", "error")
        if raw_node is not None and not isinstance(raw_node, str):
            notice(role_box, f"node 不是字符串或 null（实际是 {type_name(raw_node)}）。", "error")
        if not isinstance(raw_required, bool):
            notice(role_box, f"required 不是布尔值（实际是 {type_name(raw_required)}）。", "error")
    else:
        notice(role_box, "该角色未声明；修改任一字段即可创建。", "info")
