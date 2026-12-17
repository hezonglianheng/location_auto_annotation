# encoding: utf8
"""``dependency_rules.json5`` 表单的共享常量、折叠状态、自检与写回操作。

这里不负责绘制控件，只提供规则/变体/pattern 节点的数据结构工具与原地修改，
供 ``dependency_rules``、``dependency_pattern``、``dependency_roles`` 与入口模块
共用，避免各渲染模块互相依赖。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from nicegui import ui

from config_editor.ui.forms_common import (
    DEP_TAGS,
    REL_OPS,
    UPOS_TAGS,
    XPOS_TAGS,
    as_str_list,
    move_item,
    notify,
    unique_id,
    writable_mapping,
    writable_rows,
)

ANCHOR_ID = "anchor"
"""锚点节点名；加载器要求 pattern 恰好有一个。"""

ROLE_NAMES: tuple[str, ...] = ("figure", "ground", "event")
"""变体角色名。"""

SPAN_MODES: tuple[str, ...] = ("head", "subtree", "filtered_subtree")
"""角色取词范围。"""

ATTR_KEYS: tuple[str, ...] = ("POS", "DEP", "TAG")
"""表单会编辑的 RIGHT_ATTRS 键。"""

ATTR_OPTIONS: dict[str, tuple[str, ...]] = {
    "POS": UPOS_TAGS,
    "DEP": DEP_TAGS,
    "TAG": XPOS_TAGS,
}
"""各属性键的候选标签。"""


# ---------------------------------------------------------------------------
# 折叠状态工具
# ---------------------------------------------------------------------------


def _item_identity(item: Any, index: int) -> tuple[Any, ...]:
    """折叠状态的条目标识：优先稳定 id，缺失/非法时退回下标。"""
    if isinstance(item, dict):
        raw_id = item.get("id")
        if isinstance(raw_id, str) and raw_id:
            return ("id", raw_id)
    return ("index", index)


def _rule_state_key(scope: str, rule: Any, index: int) -> tuple[Any, ...]:
    return ("rule", scope, _item_identity(rule, index))


def _variant_state_key(
    scope: str,
    rule_identity: tuple[Any, ...],
    variant: Any,
    index: int,
) -> tuple[Any, ...]:
    return ("variant", scope, rule_identity, _item_identity(variant, index))


def _collapsible(
    box: Any,
    title: str,
    state: dict[Any, bool] | None,
    key: tuple[Any, ...] | None,
    css_class: str,
) -> Any:
    """创建一个可折叠条目；缺省展开，并独立记录自己的展开状态。"""
    expanded = True
    if state is not None and key is not None and key in state:
        expanded = bool(state[key])

    def remember(event: Any) -> None:
        if state is not None and key is not None:
            state[key] = bool(event.value)

    with box:
        panel = ui.expansion(
            title,
            value=expanded,
            on_value_change=remember,
        ).classes(f"w-full {css_class}")
    return panel


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


def _node_ids(pattern: Any) -> list[str]:
    """按出现顺序返回 pattern 中已定义的节点名。"""
    result: list[str] = []
    if not isinstance(pattern, list):
        return result
    for node in pattern:
        if not isinstance(node, dict):
            continue
        node_id = node.get("RIGHT_ID")
        if isinstance(node_id, str) and node_id and node_id not in result:
            result.append(node_id)
    return result


def _pattern_order_problems(pattern: list) -> list[str]:
    """返回「节点顺序」相关的问题：首节点带关系键、LEFT_ID 引用未定义节点。"""
    problems: list[str] = []
    first = pattern[0] if pattern else None
    if isinstance(first, dict) and ("LEFT_ID" in first or "REL_OP" in first):
        problems.append("首节点只能包含 RIGHT_ID 与 RIGHT_ATTRS")
    defined: set[str] = set()
    for index, node in enumerate(pattern):
        if not isinstance(node, dict):
            continue
        node_id = node.get("RIGHT_ID")
        if index > 0:
            left = node.get("LEFT_ID")
            if isinstance(left, str) and left and left not in defined:
                problems.append(f"节点 {node_id} 的 LEFT_ID={left} 不会在它之前定义")
        if isinstance(node_id, str) and node_id:
            defined.add(node_id)
    return problems


def _variant_problems(variant: dict) -> list[str]:
    """对当前变体做一次结构自检，返回问题列表（空表示通过）。"""
    pattern = variant.get("pattern")
    if not isinstance(pattern, list) or not pattern:
        return ["pattern 必须是非空数组。"]

    problems: list[str] = []
    seen: list[str] = []
    for index, node in enumerate(pattern):
        if not isinstance(node, dict):
            problems.append(f"pattern[{index}] 不是对象。")
            continue
        node_id = node.get("RIGHT_ID")
        if not isinstance(node_id, str) or not node_id:
            problems.append(f"pattern[{index}] 缺少 RIGHT_ID。")
            continue
        if node_id in seen:
            problems.append(f"RIGHT_ID 重复：{node_id}。")
        seen.append(node_id)
        attrs = node.get("RIGHT_ATTRS", {})
        if attrs is not None and not isinstance(attrs, dict):
            problems.append(f"节点 {node_id} 的 RIGHT_ATTRS 不是对象。")

    anchors = [
        index
        for index, node in enumerate(pattern)
        if isinstance(node, dict) and node.get("RIGHT_ID") == ANCHOR_ID
    ]
    if len(anchors) != 1:
        problems.append(f"必须恰好有一个 anchor 节点，实际 {len(anchors)} 个。")
    elif anchors[0] != 0:
        problems.append("anchor 不在第一位；建议把 anchor 放在数组第一位。")

    problems.extend(text + "。" for text in _pattern_order_problems(pattern))

    for index, node in enumerate(pattern):
        if not isinstance(node, dict) or index == 0:
            continue
        node_id = node.get("RIGHT_ID")
        left = node.get("LEFT_ID")
        if not isinstance(left, str) or not left:
            problems.append(f"节点 {node_id} 缺少 LEFT_ID。")
        rel = node.get("REL_OP")
        if not isinstance(rel, str) or not rel:
            problems.append(f"节点 {node_id} 缺少 REL_OP。")
        elif rel not in REL_OPS:
            problems.append(f"节点 {node_id} 的 REL_OP={rel} 不在已知算子表中。")

    roles = variant.get("roles")
    if not isinstance(roles, dict):
        problems.append("roles 必须是对象。")
        return problems
    unknown_roles = set(roles) - set(ROLE_NAMES)
    if unknown_roles:
        problems.append(f"roles 含未知角色 {sorted(unknown_roles)}。")
    if "figure" not in roles:
        problems.append("roles 必须声明 figure。")

    all_ids = set(seen)
    node_required: dict[str, set[bool]] = {}
    for name in ROLE_NAMES:
        role = roles.get(name)
        if role is None:
            continue
        if not isinstance(role, dict):
            problems.append(f"roles.{name} 不是对象。")
            continue
        unknown_keys = set(role) - {"node", "required", "span_mode", "allow_deps"}
        if unknown_keys:
            problems.append(f"roles.{name} 含未知字段 {sorted(unknown_keys)}。")
        node = role.get("node")
        required = role.get("required", True)
        if not isinstance(required, bool):
            problems.append(f"roles.{name}.required 必须是布尔值。")
            required = bool(required)
        if node is None:
            if required:
                problems.append(f"roles.{name} 的 node 为 null 时 required 必须是 false。")
            if "span_mode" in role or "allow_deps" in role:
                problems.append(
                    f"roles.{name} 的 node 为 null 时不能写 span_mode/allow_deps。"
                )
            continue
        if not isinstance(node, str) or not node:
            problems.append(f"roles.{name}.node 必须是非空字符串或 null。")
            continue
        if node not in all_ids:
            problems.append(f"roles.{name}.node={node} 在 pattern 中不存在。")
        node_required.setdefault(node, set()).add(required)
        span_mode = role.get("span_mode", "head")
        if span_mode not in SPAN_MODES:
            problems.append(f"roles.{name}.span_mode 非法：{span_mode!r}。")
        allow = as_str_list(role.get("allow_deps"))
        if span_mode == "filtered_subtree" and not allow:
            problems.append(f"roles.{name} 使用 filtered_subtree 时必须提供 allow_deps。")
        if span_mode != "filtered_subtree" and allow:
            problems.append(f"roles.{name} 只有 filtered_subtree 才允许 allow_deps。")
        if name == "figure" and not required:
            problems.append("figure 必须 required=true。")
        if not required and node == ANCHOR_ID:
            problems.append("anchor 不能作为可选节点。")
        if not required:
            referenced_by = [
                item.get("RIGHT_ID")
                for item in pattern
                if isinstance(item, dict) and item.get("LEFT_ID") == node
            ]
            if referenced_by:
                problems.append(
                    f"可选节点 {node} 必须是叶节点，但仍被 {referenced_by} 作为 LEFT_ID 引用。"
                )

    for node, values in node_required.items():
        if len(values) > 1:
            problems.append(f"节点 {node} 被不同 required 值的角色同时引用。")
    optional = [node for node, values in node_required.items() if values == {False}]
    if 2 ** len(optional) > 8:
        problems.append(f"可选节点组合数 {2 ** len(optional)} 超过上限 8。")
    return problems


# ---------------------------------------------------------------------------
# 写回
# ---------------------------------------------------------------------------


def _writable_attrs(node: dict) -> dict | None:
    """返回可写的 ``RIGHT_ATTRS``；缺失或为 null 时创建空对象。"""
    current = node.get("RIGHT_ATTRS")
    if current is None:
        node["RIGHT_ATTRS"] = {}
        return node["RIGHT_ATTRS"]
    return current if isinstance(current, dict) else None


def _writable_role(variant: dict, name: str) -> dict | None:
    """返回可写的 ``variant.roles[name]``；缺失时创建，类型不对时返回 ``None``。"""
    roles = variant.get("roles")
    if roles is None:
        variant["roles"] = {}
        roles = variant["roles"]
    if not isinstance(roles, dict):
        return None
    role = roles.get(name)
    if role is None:
        roles[name] = {}
        return roles[name]
    return role if isinstance(role, dict) else None


def _write_id(item: dict, value: str, on_change: Callable[[], None]) -> None:
    """写回规则/变体 id。"""
    item["id"] = value
    if not value:
        notify("id 不能为空；保存校验会拦。", "warning")
    on_change()


def _write_relation(
    node: dict,
    key: str,
    value: Any,
    on_change: Callable[[], None],
) -> None:
    """写回节点的 LEFT_ID / REL_OP。"""
    if value is None:
        notify(f"{key} 必填。", "negative")
        return
    node[key] = value
    on_change()


def _new_variant(existing_ids: list[str]) -> dict[str, Any]:
    """新建一个最小可编辑变体。"""
    return {
        "id": unique_id("new_variant", existing_ids),
        "pattern": [
            {"RIGHT_ID": ANCHOR_ID, "RIGHT_ATTRS": {}},
            {
                "LEFT_ID": ANCHOR_ID,
                "REL_OP": ">",
                "RIGHT_ID": "figure",
                "RIGHT_ATTRS": {},
            },
        ],
        "roles": {
            "figure": {"node": "figure", "required": True},
            "ground": {"node": None, "required": False},
            "event": {"node": None, "required": False},
        },
    }


def _new_rule(existing_ids: list[str]) -> dict[str, Any]:
    """新建一条带一个默认变体的规则。"""
    return {"id": unique_id("new_rule", existing_ids), "variants": [_new_variant([])]}


def _add_backend(
    data: dict,
    name: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """添加一个后端分支（已存在则不重复）。"""
    backends = writable_mapping(data, "backends")
    if backends is None:
        notify("backends 不是对象，无法添加后端。", "negative")
        return
    if name in backends:
        notify(f"后端 {name} 已存在。", "warning")
        return
    backends[name] = {"rules": [_new_rule([])]}
    rebuild()
    on_change()


def _add_rule(
    backend: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    *,
    state: dict[Any, bool] | None = None,
    scope: str = "",
) -> None:
    """在某个后端末尾追加一条规则（新增项默认展开）。"""
    rules = writable_rows(backend, "rules")
    if rules is None:
        notify("rules 不是数组，无法添加规则。", "negative")
        return
    existing = [item.get("id") for item in rules if isinstance(item, dict)]
    new_rule = _new_rule([str(value) for value in existing if isinstance(value, str)])
    rules.append(new_rule)
    if state is not None:
        state[_rule_state_key(scope, new_rule, len(rules) - 1)] = True
    rebuild()
    on_change()


def _add_variant(
    rule: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    *,
    state: dict[Any, bool] | None = None,
    scope: str = "",
    rule_identity: tuple[Any, ...] = ("index", 0),
) -> None:
    """在一条规则末尾追加一个变体（新增项默认展开）。"""
    variants = writable_rows(rule, "variants")
    if variants is None:
        notify("variants 不是数组，无法添加变体。", "negative")
        return
    existing = [item.get("id") for item in variants if isinstance(item, dict)]
    new_variant = _new_variant(
        [str(value) for value in existing if isinstance(value, str)]
    )
    variants.append(new_variant)
    if state is not None:
        state[
            _variant_state_key(scope, rule_identity, new_variant, len(variants) - 1)
        ] = True
    rebuild()
    on_change()


def _add_node(
    variant: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """在 pattern 末尾追加一个节点；pattern 为空时先补上 anchor。"""
    pattern = writable_rows(variant, "pattern")
    if pattern is None:
        notify("pattern 不是数组，无法添加节点。", "negative")
        return
    if not pattern:
        pattern.append({"RIGHT_ID": ANCHOR_ID, "RIGHT_ATTRS": {}})
    existing = _node_ids(pattern)
    new_id = unique_id("new_node", existing)
    left = existing[-1] if existing else ANCHOR_ID
    pattern.append(
        {
            "LEFT_ID": left,
            "REL_OP": ">",
            "RIGHT_ID": new_id,
            "RIGHT_ATTRS": {},
        }
    )
    rebuild()
    on_change()


def _rename_node(
    variant: dict,
    pattern: list,
    index: int,
    new_raw: Any,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """重命名节点，并同步更新 LEFT_ID 与 ``roles.*.node`` 引用。"""
    node = pattern[index]
    if not isinstance(node, dict):
        notify("该节点不是对象，无法重命名。", "negative")
        return
    old = node.get("RIGHT_ID")
    new = str(new_raw or "").strip()
    if not new:
        notify("节点名不能为空。", "negative")
        return
    if new == old:
        return
    if not isinstance(old, str) or not old:
        notify("该节点缺少 RIGHT_ID，无法重命名。", "negative")
        return
    if new == ANCHOR_ID:
        notify("不能把其他节点改名为 anchor（pattern 必须恰好有一个 anchor）。", "negative")
        return
    if new in _node_ids(pattern):
        notify(f"节点名已存在：{new}", "negative")
        return
    node["RIGHT_ID"] = new
    for other in pattern:
        if isinstance(other, dict) and other.get("LEFT_ID") == old:
            other["LEFT_ID"] = new
    roles = variant.get("roles")
    if isinstance(roles, dict):
        for role in roles.values():
            if isinstance(role, dict) and role.get("node") == old:
                role["node"] = new
    rebuild()
    on_change()


def _delete_node(
    variant: dict,
    pattern: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """删除节点；仍被 LEFT_ID 或 ``roles.*.node`` 引用时阻止并提示。"""
    node = pattern[index]
    is_anchor = isinstance(node, dict) and node.get("RIGHT_ID") == ANCHOR_ID
    if index == 0 or is_anchor:
        notify("首节点与 anchor 节点不能删除。", "negative")
        return
    node_id = node.get("RIGHT_ID") if isinstance(node, dict) else None
    if isinstance(node_id, str) and node_id:
        referenced_by = [
            item.get("RIGHT_ID")
            for item in pattern
            if isinstance(item, dict) and item is not node and item.get("LEFT_ID") == node_id
        ]
        role_refs: list[str] = []
        roles = variant.get("roles")
        if isinstance(roles, dict):
            for name, role in roles.items():
                if isinstance(role, dict) and role.get("node") == node_id:
                    role_refs.append(str(name))
        if referenced_by or role_refs:
            notify(
                f"节点 {node_id} 仍被引用（LEFT_ID：{referenced_by}；roles：{role_refs}），"
                "不能删除；请先解除引用。",
                "negative",
            )
            return
    pattern.pop(index)
    rebuild()
    on_change()


def _move_node(
    variant: dict,
    pattern: list,
    index: int,
    delta: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """上移/下移节点；移动后结构失效时阻止并提示。"""
    node = pattern[index]
    is_anchor = isinstance(node, dict) and node.get("RIGHT_ID") == ANCHOR_ID
    if index == 0 or is_anchor:
        notify("首节点与 anchor 节点不能移动。", "negative")
        return
    target = index + delta
    if target < 0 or target >= len(pattern):
        return
    proposed = list(pattern)
    item = proposed.pop(index)
    proposed.insert(target, item)
    problems = _pattern_order_problems(proposed)
    if problems:
        notify("移动后结构会失效：" + "；".join(problems) + "。", "negative")
        return
    pattern[:] = proposed
    rebuild()
    on_change()


def _move_item(
    items: list,
    index: int,
    delta: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """上移/下移规则或变体。"""
    if move_item(items, index, delta):
        rebuild()
        on_change()


def _delete_item(
    items: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """删除一条规则或变体。"""
    if 0 <= index < len(items):
        items.pop(index)
        rebuild()
        on_change()
