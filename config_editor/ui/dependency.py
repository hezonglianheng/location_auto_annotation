# encoding: utf8
"""``dependency_rules.json5`` 的表单编辑器。

字段与联动：

- ``anchors.upos`` / ``anchors.xpos``：多选可输入标签；
- ``backends``：为已有后端各显示一个区块；提供「添加 stanza/spacy 后端」（已存在则
  不重复）；未知后端键原样保留、不提供编辑也不会被删除；
- ``rules`` / ``variants``：id 文本框，支持添加、删除、上移、下移。数组顺序就是
  优先级，编辑器不会自动排序；
- ``pattern``：首节点固定（不写 LEFT_ID/REL_OP、不可移动/删除），``anchor`` 节点
  同样锁定；其余节点可增删、上移、下移、重命名。重命名会同步更新后续节点的
  ``LEFT_ID`` 与 ``roles.*.node``；仍被引用的节点禁止删除；移动后若出现「引用了
  尚未定义的节点」或「首节点带 LEFT_ID/REL_OP」则阻止并提示；
- ``RIGHT_ATTRS``：只编辑 ``POS`` / ``DEP`` / ``TAG``，其他键（含未知键）原样保留；
- ``roles``：figure/ground/event 三行，``node`` 可选「无」，``allow_deps`` 仅在
  ``filtered_subtree`` 时显示；``node`` 置空时会自动清掉 span 配置并把
  ``required`` 置为 false，``node`` 从空改为节点时 ``required`` 默认置为 true。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from nicegui import ui

from config_editor.ui.forms_common import (
    BACKEND_NAMES,
    DEP_TAGS,
    REL_OPS,
    UPOS_TAGS,
    XPOS_TAGS,
    as_str_list,
    attr_shape,
    attr_values,
    card,
    choice_select,
    form_root,
    move_item,
    notice,
    notify,
    read_rows,
    row_box,
    section,
    set_attr_values,
    small_button,
    tags_select,
    text_input,
    title_label,
    toggle,
    type_name,
    unique_id,
    writable_mapping,
    writable_rows,
)

__all__ = ["render_dependency"]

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


def render_dependency(
    container: Any,
    data: dict,
    on_change: Callable[[], None],
    *,
    project_root: str | Path | None = None,
) -> None:
    """在 ``container`` 内渲染依存规则表单；``data`` 原地修改并回调 ``on_change``。"""
    del project_root  # 保留参数兼容旧调用；说明文档入口已移至顶部“说明文档”按钮。
    state = getattr(container, "_config_editor_dependency_state", None)
    if not isinstance(state, dict):
        state = {}
        try:
            setattr(container, "_config_editor_dependency_state", state)
        except Exception:  # noqa: BLE001
            pass
    root = form_root(container, "dependency")
    if not isinstance(data, dict):
        with root:
            notice(root, "顶层不是对象，无法用表单编辑；请在源码预览中修正。", "error")
        return

    def rebuild() -> None:
        root.clear()
        with root:
            _render_body(root, data, on_change, rebuild, state)

    rebuild()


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
# 主体
# ---------------------------------------------------------------------------


def _render_body(
    root: Any,
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    state: dict[Any, bool] | None = None,
) -> None:
    """渲染整张表单。"""
    notice(
        root,
        "依存规则：数组顺序就是优先级，编辑器不会自动排序。"
        "保存时会做结构校验，并把模式编译进 spaCy DependencyMatcher。",
        "info",
    )
    unknown = set(data) - {"anchors", "backends"}
    if unknown:
        notice(
            root,
            f"顶层含未识别字段 {sorted(unknown)}；顶层 roles 会被加载器直接拒绝。",
            "warn",
        )
    _render_anchors(root, data, on_change)
    _render_backends(root, data, on_change, rebuild, state)


def _render_anchors(root: Any, data: dict, on_change: Callable[[], None]) -> None:
    """渲染 ``anchors.upos`` / ``anchors.xpos``。"""
    anchors = data.get("anchors")
    panel = section(root, "锚点 anchors")
    if anchors is None:
        notice(panel, "anchors 缺失；编辑 upos/xpos 时会自动创建。", "error")
        source: dict = {}
    elif not isinstance(anchors, dict):
        notice(
            panel,
            f"anchors 不是对象（实际是 {type_name(anchors)}），表单无法编辑。",
            "error",
        )
        return
    else:
        source = anchors

    def write(key: str, values: list[str]) -> None:
        target = writable_mapping(data, "anchors")
        if target is None:
            notify("anchors 不是对象，无法写入。", "negative")
            return
        target[key] = list(values)
        on_change()

    box = row_box(panel)
    tags_select(
        box,
        "upos（锚点 UPOS，留空＝不限）",
        as_str_list(source.get("upos")),
        UPOS_TAGS,
        lambda values: write("upos", values),
        hint="锚点词表自动读取规则文件同目录下唯一的 vocab.json5（旧 *_vocab.json5 兼容）。",
    )
    tags_select(
        box,
        "xpos（锚点 XPOS，留空＝不限）",
        as_str_list(source.get("xpos")),
        XPOS_TAGS,
        lambda values: write("xpos", values),
    )


def _render_backends(
    root: Any,
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    state: dict[Any, bool] | None = None,
) -> None:
    """渲染 ``backends`` 下的每个后端区块与「添加后端」按钮。"""
    backends = data.get("backends")
    panel = section(root, "后端 backends")
    if backends is None:
        notice(panel, "backends 缺失；用下方按钮添加后端。", "error")
    elif not isinstance(backends, dict):
        notice(
            panel,
            f"backends 不是对象（实际是 {type_name(backends)}），表单无法编辑。",
            "error",
        )
        return
    else:
        if not backends:
            notice(panel, "backends 至少需要配置一个后端。", "error")
        for name in list(backends.keys()):
            _render_backend(panel, backends, name, on_change, rebuild, state)
        unknown = [name for name in backends if name not in BACKEND_NAMES]
        if unknown:
            notice(
                panel,
                f"含未知后端 {unknown}；原样保留、不提供编辑，但保存校验会拒绝。",
                "error",
            )

    add_box = row_box(panel)
    for name in BACKEND_NAMES:
        exists = isinstance(backends, dict) and name in backends
        small_button(
            add_box,
            f"添加 {name} 后端",
            lambda backend=name: _add_backend(data, backend, on_change, rebuild),
            icon="add",
            disabled=exists,
        )


def _render_backend(
    panel: Any,
    backends: dict,
    name: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    state: dict[Any, bool] | None = None,
) -> None:
    """渲染一个后端区块。"""
    backend = backends.get(name)
    box = card(panel)
    title_label(box, f"后端 {name}")
    if name not in BACKEND_NAMES:
        count = len(backend.get("rules", [])) if isinstance(backend, dict) else 0
        notice(
            box,
            f"未知后端（原样保留，不会被删除）；当前含 {count} 条规则。"
            "加载器只接受 stanza/spacy。",
            "error",
        )
        return
    if not isinstance(backend, dict):
        notice(
            box,
            f"backends.{name} 不是对象（实际是 {type_name(backend)}），表单无法编辑。",
            "error",
        )
        return

    rules, error = read_rows(backend, "rules")
    if error:
        notice(box, error, "error")
        return
    if not rules:
        notice(box, f"backends.{name}.rules 不能为空；请添加规则。", "error")
    for index in range(len(rules)):
        _render_rule(box, rules, index, on_change, rebuild, state=state, scope=name)
    small_button(
        box,
        "添加规则",
        lambda: _add_rule(backend, on_change, rebuild, state=state, scope=name),
        icon="add",
    )


def _render_rule(
    box: Any,
    rules: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    *,
    state: dict[Any, bool] | None = None,
    scope: str = "",
) -> None:
    """渲染一条规则及其变体（规则本身可独立折叠）。"""
    rule = rules[index]
    if not isinstance(rule, dict):
        _render_broken_item(box, rules, index, "规则", on_change, rebuild)
        return

    rule_identity = _item_identity(rule, index)
    rule_key = _rule_state_key(scope, rule, index)
    raw_id = rule.get("id")
    title = f"规则 #{index + 1}"
    if isinstance(raw_id, str) and raw_id:
        title += f" · {raw_id}"
    rule_box = _collapsible(box, title, state, rule_key, "ce-rule-expansion")
    with rule_box:
        head = row_box(rule_box)
        title_label(head, f"规则 #{index + 1}")
        text_input(
            head,
            "id（同一后端内唯一）",
            rule.get("id"),
            lambda value: _write_id(rule, value, on_change),
        )
        _render_item_actions(head, rules, index, on_change, rebuild)

        variants, error = read_rows(rule, "variants")
        if error:
            notice(rule_box, error, "error")
            return
        if not variants:
            notice(rule_box, "规则至少需要一个 variant；请添加变体。", "error")
        for variant_index in range(len(variants)):
            _render_variant(
                rule_box,
                variants,
                variant_index,
                on_change,
                rebuild,
                state=state,
                scope=scope,
                rule_identity=rule_identity,
            )
        small_button(
            rule_box,
            "添加变体",
            lambda: _add_variant(
                rule,
                on_change,
                rebuild,
                state=state,
                scope=scope,
                rule_identity=rule_identity,
            ),
            icon="add",
        )


def _render_variant(
    box: Any,
    variants: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    *,
    state: dict[Any, bool] | None = None,
    scope: str = "",
    rule_identity: tuple[Any, ...] = ("index", 0),
) -> None:
    """渲染一个变体：pattern + roles + 自检提示（变体独立折叠）。"""
    variant = variants[index]
    if not isinstance(variant, dict):
        _render_broken_item(box, variants, index, "变体", on_change, rebuild)
        return

    variant_key = _variant_state_key(scope, rule_identity, variant, index)
    raw_id = variant.get("id")
    title = f"变体 #{index + 1}"
    if isinstance(raw_id, str) and raw_id:
        title += f" · {raw_id}"
    variant_box = _collapsible(box, title, state, variant_key, "ce-variant-expansion")
    with variant_box:
        head = row_box(variant_box)
        title_label(head, f"变体 #{index + 1}")
        text_input(
            head,
            "id（同一规则内唯一）",
            variant.get("id"),
            lambda value: _write_id(variant, value, on_change),
        )
        _render_item_actions(head, variants, index, on_change, rebuild)

        _render_pattern(variant_box, variant, on_change, rebuild)
        _render_roles(variant_box, variant, on_change, rebuild)

        problems = _variant_problems(variant)
        if problems:
            for text in problems:
                notice(variant_box, text, "error")
        else:
            notice(variant_box, "结构自检通过；保存时仍会用加载器与 spaCy 编译再校验一次。", "ok")


# ---------------------------------------------------------------------------
# pattern
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# roles
# ---------------------------------------------------------------------------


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


def _render_item_actions(
    box: Any,
    items: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染规则/变体的上移、下移、删除按钮。"""
    small_button(
        box,
        "上移",
        lambda: _move_item(items, index, -1, on_change, rebuild),
        icon="arrow_upward",
        disabled=index <= 0,
    )
    small_button(
        box,
        "下移",
        lambda: _move_item(items, index, 1, on_change, rebuild),
        icon="arrow_downward",
        disabled=index >= len(items) - 1,
    )
    small_button(
        box,
        "删除",
        lambda: _delete_item(items, index, on_change, rebuild),
        icon="delete",
        color="negative",
    )


def _render_broken_item(
    box: Any,
    items: list,
    index: int,
    label: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染一条类型不对的规则/变体：只允许移动或删除。"""
    broken_box = card(box)
    notice(
        broken_box,
        f"{label}[{index}] 不是对象（实际是 {type_name(items[index])}），"
        "表单无法编辑其字段；可以移动或删除它。",
        "error",
    )
    actions = row_box(broken_box)
    _render_item_actions(actions, items, index, on_change, rebuild)
