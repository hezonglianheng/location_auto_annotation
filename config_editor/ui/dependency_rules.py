# encoding: utf8
"""``dependency_rules.json5`` 表单主体：锚点、后端、规则与变体的渲染。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from config_editor.ui.dependency_model import (
    _add_backend,
    _add_rule,
    _add_variant,
    _collapsible,
    _delete_item,
    _item_identity,
    _move_item,
    _rule_state_key,
    _variant_problems,
    _variant_state_key,
    _write_id,
)
from config_editor.ui.dependency_pattern import _render_pattern
from config_editor.ui.dependency_roles import _render_roles
from config_editor.ui.forms_common import (
    BACKEND_NAMES,
    UPOS_TAGS,
    XPOS_TAGS,
    as_str_list,
    card,
    notice,
    notify,
    read_rows,
    row_box,
    section,
    small_button,
    tags_select,
    text_input,
    title_label,
    type_name,
    writable_mapping,
)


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
