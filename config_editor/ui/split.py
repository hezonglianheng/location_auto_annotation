# encoding: utf8
"""``split_rules.json5`` 的表单编辑器。

字段与联动：

- ``enabled``：开关；
- ``exact_splits``：动态行，``source`` 文本框、``to`` 有序片段（逗号/空格分隔）、
  ``backends`` 多选、``upos``/``xpos`` 多选可输入；支持添加、删除、上移、下移；
- ``suffix_rules``：动态行，``suffix`` 文本框、``keep_prefix`` 开关、
  ``backends`` 多选、``upos``/``xpos`` 多选可输入；支持添加、删除、上移、下移；
- ``protected_words``、``suffix_exclude``：每行一项的文本域；
- 实时提示：``to`` 至少两段、拼接结果必须等于 ``source``、``source`` 不能出现在
  ``protected_words``、``suffix`` 不能出现在 ``suffix_exclude``。这些提示只是辅助，
  最终由保存时的加载器校验拦截。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from config_editor.ui.forms_common import (
    BACKEND_NAMES,
    UPOS_TAGS,
    XPOS_TAGS,
    as_str_list,
    card,
    form_root,
    move_item,
    multi_select,
    notice,
    notify,
    parse_segments,
    read_rows,
    row_box,
    section,
    small_button,
    string_list_area,
    tags_select,
    text_input,
    title_label,
    toggle,
    type_name,
    writable_rows,
)

__all__ = ["render_split"]


def render_split(container: Any, data: dict, on_change: Callable[[], None]) -> None:
    """在 ``container`` 内渲染分词修正表表单；``data`` 原地修改并回调 ``on_change``。"""
    root = form_root(container, "split")
    if not isinstance(data, dict):
        with root:
            notice(root, "顶层不是对象，无法用表单编辑；请在源码预览中修正。", "error")
        return

    refreshers: list[Callable[[], None]] = []

    def rebuild() -> None:
        root.clear()
        refreshers.clear()
        with root:
            _render_body(root, data, on_change, rebuild, refreshers)

    rebuild()


# ---------------------------------------------------------------------------
# 主体
# ---------------------------------------------------------------------------


def _render_body(
    root: Any,
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    refreshers: list[Callable[[], None]],
) -> None:
    """渲染整张表单。"""
    notice(
        root,
        "分词修正表：只改切分，不改字符序列。保存时会用现有加载器校验。",
        "info",
    )
    _render_enabled(root, data, on_change)

    exact_rows, exact_error = read_rows(data, "exact_splits")
    exact_panel = section(root, f"精确拆分 exact_splits（{len(exact_rows or [])} 条）")
    if exact_error:
        notice(exact_panel, exact_error, "error")
    else:
        for index in range(len(exact_rows or [])):
            _render_exact_row(
                exact_panel, data, exact_rows, index, on_change, rebuild, refreshers
            )
        small_button(
            exact_panel,
            "添加一条精确拆分",
            lambda: _add_row(data, "exact_splits", _new_exact_split, on_change, rebuild),
            icon="add",
        )

    suffix_rows, suffix_error = read_rows(data, "suffix_rules")
    suffix_panel = section(root, f"后缀规则 suffix_rules（{len(suffix_rows or [])} 条）")
    if suffix_error:
        notice(suffix_panel, suffix_error, "error")
    else:
        for index in range(len(suffix_rows or [])):
            _render_suffix_row(
                suffix_panel, data, suffix_rows, index, on_change, rebuild, refreshers
            )
        small_button(
            suffix_panel,
            "添加一条后缀规则",
            lambda: _add_row(data, "suffix_rules", _new_suffix_rule, on_change, rebuild),
            icon="add",
        )

    _render_word_lists(root, data, on_change, refreshers)


def _render_enabled(root: Any, data: dict, on_change: Callable[[], None]) -> None:
    """渲染 ``enabled`` 开关。"""
    box = row_box(root)
    value = data.get("enabled", True)
    shown = value if isinstance(value, bool) else True

    def set_enabled(new_value: bool) -> None:
        data["enabled"] = bool(new_value)
        on_change()

    toggle(box, "启用分词修正（enabled）", shown, set_enabled)
    if "enabled" in data and not isinstance(value, bool):
        notice(
            root,
            f"enabled 不是布尔值（实际是 {type_name(value)}），表单按 true 显示；"
            "修改后会被写成布尔值。",
            "warn",
        )


def _render_word_lists(
    root: Any,
    data: dict,
    on_change: Callable[[], None],
    refreshers: list[Callable[[], None]],
) -> None:
    """渲染 ``protected_words`` 与 ``suffix_exclude`` 两个文本域。"""
    panel = section(root, "整词保护与后缀排除")

    def set_protected(values: list[str]) -> None:
        data["protected_words"] = list(values)
        _refresh_all(refreshers)
        on_change()

    def set_exclude(values: list[str]) -> None:
        data["suffix_exclude"] = list(values)
        _refresh_all(refreshers)
        on_change()

    string_list_area(
        panel,
        "protected_words（每行一项）",
        as_str_list(data.get("protected_words")),
        set_protected,
        hint="命中的 token 不参与任何拆分；exact_splits 的 source 不能出现在这里。",
    )
    string_list_area(
        panel,
        "suffix_exclude（每行一项）",
        as_str_list(data.get("suffix_exclude")),
        set_exclude,
        hint="这些后缀不参与后缀切分；suffix_rules 的 suffix 不能出现在这里。",
    )
    for key in ("protected_words", "suffix_exclude"):
        raw = data.get(key)
        if raw is not None and not isinstance(raw, (list, tuple, str)):
            notice(
                panel,
                f"{key} 既不是字符串也不是数组（实际是 {type_name(raw)}），"
                "表单按空列表显示；编辑后会被写成数组。",
                "warn",
            )


# ---------------------------------------------------------------------------
# 行
# ---------------------------------------------------------------------------


def _render_exact_row(
    panel: Any,
    data: dict,
    rows: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    refreshers: list[Callable[[], None]],
) -> None:
    """渲染一条 ``exact_splits`` 记录。"""
    item = rows[index]
    if not isinstance(item, dict):
        _render_broken_row(panel, rows, index, "exact_splits", on_change, rebuild)
        return

    box = card(panel)
    head = row_box(box)
    title_label(head, f"#{index + 1}")

    ok_label = notice(box, "", "ok")
    bad_label = notice(box, "", "error")

    def refresh_hint() -> None:
        if ok_label.is_deleted or bad_label.is_deleted:
            return
        text, is_ok = _exact_hint(data, item)
        ok_label.set_text(text)
        bad_label.set_text("" if is_ok else text)
        ok_label.set_visibility(is_ok)
        bad_label.set_visibility(not is_ok)

    refreshers.append(refresh_hint)

    def set_source(value: str) -> None:
        item["source"] = value
        refresh_hint()
        on_change()

    def set_to(value: str) -> None:
        item["to"] = parse_segments(value)
        refresh_hint()
        on_change()

    text_input(head, "source（原词）", item.get("source"), set_source)
    text_input(
        head,
        "to（片段，用逗号或空格分隔，至少两段）",
        ", ".join(as_str_list(item.get("to"))),
        set_to,
    )

    raw_source = item.get("source")
    if raw_source is not None and not isinstance(raw_source, str):
        notice(box, f"source 不是字符串（实际是 {type_name(raw_source)}）。", "error")
    raw_to = item.get("to")
    if raw_to is not None and not isinstance(raw_to, (list, tuple, str)):
        notice(box, f"to 不是字符串或数组（实际是 {type_name(raw_to)}）。", "error")

    tags = row_box(box)
    multi_select(
        tags,
        "backends（留空＝全部后端）",
        as_str_list(item.get("backends")),
        BACKEND_NAMES,
        lambda values: _write_list(item, "backends", values, on_change),
    )
    tags_select(
        tags,
        "upos（留空＝不限）",
        as_str_list(item.get("upos")),
        UPOS_TAGS,
        lambda values: _write_list(item, "upos", values, on_change),
    )
    tags_select(
        tags,
        "xpos（留空＝不限）",
        as_str_list(item.get("xpos")),
        XPOS_TAGS,
        lambda values: _write_list(item, "xpos", values, on_change),
    )

    _render_row_actions(box, rows, index, on_change, rebuild)
    refresh_hint()


def _render_suffix_row(
    panel: Any,
    data: dict,
    rows: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
    refreshers: list[Callable[[], None]],
) -> None:
    """渲染一条 ``suffix_rules`` 记录。"""
    item = rows[index]
    if not isinstance(item, dict):
        _render_broken_row(panel, rows, index, "suffix_rules", on_change, rebuild)
        return

    box = card(panel)
    head = row_box(box)
    title_label(head, f"#{index + 1}")

    ok_label = notice(box, "", "ok")
    bad_label = notice(box, "", "error")

    def refresh_hint() -> None:
        if ok_label.is_deleted or bad_label.is_deleted:
            return
        text, is_ok = _suffix_hint(data, item)
        ok_label.set_text(text)
        bad_label.set_text("" if is_ok else text)
        ok_label.set_visibility(is_ok)
        bad_label.set_visibility(not is_ok)

    refreshers.append(refresh_hint)

    def set_suffix(value: str) -> None:
        item["suffix"] = value
        refresh_hint()
        on_change()

    def set_keep_prefix(value: bool) -> None:
        item["keep_prefix"] = bool(value)
        on_change()

    text_input(head, "suffix（后缀）", item.get("suffix"), set_suffix)
    toggle(head, "keep_prefix（保留前缀）", item.get("keep_prefix", True), set_keep_prefix)

    raw_suffix = item.get("suffix")
    if raw_suffix is not None and not isinstance(raw_suffix, str):
        notice(box, f"suffix 不是字符串（实际是 {type_name(raw_suffix)}）。", "error")
    raw_keep = item.get("keep_prefix", True)
    if not isinstance(raw_keep, bool):
        notice(box, f"keep_prefix 不是布尔值（实际是 {type_name(raw_keep)}）。", "error")

    tags = row_box(box)
    multi_select(
        tags,
        "backends（留空＝全部后端）",
        as_str_list(item.get("backends")),
        BACKEND_NAMES,
        lambda values: _write_list(item, "backends", values, on_change),
    )
    tags_select(
        tags,
        "upos（留空＝不限）",
        as_str_list(item.get("upos")),
        UPOS_TAGS,
        lambda values: _write_list(item, "upos", values, on_change),
    )
    tags_select(
        tags,
        "xpos（留空＝不限）",
        as_str_list(item.get("xpos")),
        XPOS_TAGS,
        lambda values: _write_list(item, "xpos", values, on_change),
    )

    _render_row_actions(box, rows, index, on_change, rebuild)
    refresh_hint()


def _render_broken_row(
    panel: Any,
    rows: list,
    index: int,
    key: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染一条类型不对的记录：只允许移动或删除，不改其内容。"""
    box = card(panel)
    notice(
        box,
        f"{key}[{index}] 不是对象（实际是 {type_name(rows[index])}），"
        "表单无法编辑其字段；可以移动或删除它。",
        "error",
    )
    _render_row_actions(box, rows, index, on_change, rebuild)


def _render_row_actions(
    box: Any,
    rows: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染一行的上移/下移/删除按钮。"""
    actions = row_box(box)
    small_button(
        actions,
        "上移",
        lambda: _move_row(rows, index, -1, on_change, rebuild),
        icon="arrow_upward",
        disabled=index <= 0,
    )
    small_button(
        actions,
        "下移",
        lambda: _move_row(rows, index, 1, on_change, rebuild),
        icon="arrow_downward",
        disabled=index >= len(rows) - 1,
    )
    small_button(
        actions,
        "删除",
        lambda: _delete_row(rows, index, on_change, rebuild),
        icon="delete",
        color="negative",
    )


# ---------------------------------------------------------------------------
# 提示与写回
# ---------------------------------------------------------------------------


def _exact_hint(data: dict, item: dict) -> tuple[str, bool]:
    """返回一条 ``exact_splits`` 记录的实时提示与是否通过。"""
    raw_source = item.get("source")
    source = raw_source if isinstance(raw_source, str) else ""
    pieces = as_str_list(item.get("to"))
    problems: list[str] = []
    if not source:
        problems.append("source 不能为空")
    if len(pieces) < 2:
        problems.append("to 至少需要两个非空片段")
    joined = "".join(pieces)
    if pieces and joined != source:
        problems.append(f"拼接结果「{joined}」与 source「{source}」不一致")
    if source and source in set(as_str_list(data.get("protected_words"))):
        problems.append("source 出现在 protected_words 中")
    if problems:
        return "；".join(problems) + "（保存时校验会拦）。", False
    return f"共 {len(pieces)} 个片段，拼接结果与 source 一致。", True


def _suffix_hint(data: dict, item: dict) -> tuple[str, bool]:
    """返回一条 ``suffix_rules`` 记录的实时提示与是否通过。"""
    raw_suffix = item.get("suffix")
    suffix = raw_suffix if isinstance(raw_suffix, str) else ""
    problems: list[str] = []
    if not suffix:
        problems.append("suffix 不能为空")
    if suffix and suffix in set(as_str_list(data.get("suffix_exclude"))):
        problems.append("suffix 出现在 suffix_exclude 中")
    if problems:
        return "；".join(problems) + "（保存时校验会拦）。", False
    return "后缀规则：命中后按 keep_prefix 决定是否保留前缀。", True


def _refresh_all(refreshers: list[Callable[[], None]]) -> None:
    """刷新所有行的实时提示（词表变化会影响 source/suffix 的冲突判断）。"""
    for refresher in list(refreshers):
        refresher()


def _write_list(
    item: dict,
    key: str,
    values: list[str],
    on_change: Callable[[], None],
) -> None:
    """把多选结果写回记录。"""
    item[key] = list(values)
    on_change()


def _new_exact_split() -> dict[str, Any]:
    """新建一条空的精确拆分；需要用户补全 source 与 to。"""
    return {"source": "", "to": [], "backends": [], "upos": [], "xpos": []}


def _new_suffix_rule() -> dict[str, Any]:
    """新建一条空的后缀规则；需要用户补全 suffix。"""
    return {
        "suffix": "",
        "keep_prefix": True,
        "backends": [],
        "upos": [],
        "xpos": [],
    }


def _add_row(
    data: dict,
    key: str,
    factory: Callable[[], dict[str, Any]],
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """在 ``data[key]`` 末尾追加一条新记录。"""
    rows = writable_rows(data, key)
    if rows is None:
        notify(f"{key} 不是数组，无法添加。", "negative")
        return
    rows.append(factory())
    rebuild()
    on_change()


def _move_row(
    rows: list,
    index: int,
    delta: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """上移/下移一条记录。"""
    if move_item(rows, index, delta):
        rebuild()
        on_change()


def _delete_row(
    rows: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """删除一条记录。"""
    if 0 <= index < len(rows):
        rows.pop(index)
        rebuild()
        on_change()
