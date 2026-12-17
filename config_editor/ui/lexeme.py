# encoding: utf8
"""``role_lexeme.json5`` 的表单编辑器。

字段与联动：

- ``version``：数字输入（>= 1 的整数）；只提示「修改配置后请递增 version」，
  编辑器不会自动修改它；
- ``concepts``：动态命名对象，支持添加、删除、重命名概念。
  重命名会同步更新所有 ``roles.*.any_of`` 引用；仍被引用的概念禁止删除；
- ``concepts.*.omw.roots``：动态行，``lemma`` 文本框 + ``pos`` 下拉（n/v/a/r/s）；
  字符串简写照常显示，一旦编辑就统一写成对象；
- ``concepts.*.hownet.roots``：每行一项的文本域，为空时删除 ``hownet`` 键；
- ``roles``：figure/ground/event 三张固定卡片，``enabled`` 关闭时其余字段灰显但保留。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from config_editor.ui.forms_common import (
    UPOS_TAGS,
    as_str_list,
    card,
    choice_select,
    form_root,
    multi_select,
    notice,
    notify,
    number_input,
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
    unique_id,
    writable_mapping,
    writable_rows,
)

__all__ = ["render_lexeme"]

ROLE_NAMES: tuple[str, ...] = ("figure", "ground", "event")
"""语义角色名（加载器只认这三个）。"""

ROOT_POS_OPTIONS: tuple[str, ...] = ("n", "v", "a", "r", "s")
"""OMW 词性代码。"""

OOV_OPTIONS: tuple[str, ...] = ("uncertain", "reject")
"""词网查不到词条时的策略。"""

DEFAULT_SKIP_UPOS: tuple[str, ...] = ("PROPN", "PRON")
"""``skip_upos`` 省略时加载器使用的默认值。"""


def render_lexeme(
    container: Any,
    data: dict,
    on_change: Callable[[], None],
    *,
    project_root: str | Path | None = None,
) -> None:
    """在 ``container`` 内渲染语义角色词网表单；``data`` 原地修改并回调 ``on_change``。"""
    del project_root  # 保留参数兼容旧调用；说明文档入口已移至顶部“说明文档”按钮。
    root = form_root(container, "lexeme")
    if not isinstance(data, dict):
        with root:
            notice(root, "顶层不是对象，无法用表单编辑；请在源码预览中修正。", "error")
        return

    def rebuild() -> None:
        root.clear()
        with root:
            _render_body(root, data, on_change, rebuild)

    rebuild()


# ---------------------------------------------------------------------------
# 主体
# ---------------------------------------------------------------------------


def _render_body(
    root: Any,
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染整张表单。"""
    notice(
        root,
        "语义角色 × 词网根概念配置。根词一律写英文；保存时会用现有加载器校验。",
        "info",
    )
    _render_version(root, data, on_change)
    _render_concepts(root, data, on_change, rebuild)
    _render_roles(root, data, on_change, rebuild)


def _render_version(root: Any, data: dict, on_change: Callable[[], None]) -> None:
    """渲染 ``version`` 数字输入；只提示，不自动递增。"""
    box = row_box(root)
    raw = data.get("version", 1)
    valid = isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1
    status = notice(root, "", "error")

    def set_version(value: Any) -> None:
        if value is None:
            status.set_text("version 不能为空；请输入 >= 1 的整数。")
            return
        number = round(float(value))
        if number < 1:
            status.set_text("version 必须是 >= 1 的整数。")
            return
        status.set_text("")
        if data.get("version") == number and isinstance(data.get("version"), int):
            return
        data["version"] = number
        on_change()

    number_input(box, "version（配置版本，>= 1 的整数）", raw if valid else 1, set_version, minimum=1)
    notice(root, "修改配置后请递增 version；编辑器不会自动修改它。", "info")
    if not valid:
        notice(
            root,
            f"version 当前值非法（{raw!r}），保存校验会失败；请改成 >= 1 的整数。",
            "error",
        )


# ---------------------------------------------------------------------------
# 概念
# ---------------------------------------------------------------------------


def _render_concepts(
    root: Any,
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染 ``concepts`` 动态命名对象。"""
    concepts = data.get("concepts")
    count = len(concepts) if isinstance(concepts, dict) else 0
    panel = section(root, f"概念 concepts（{count} 个）")
    if concepts is None:
        notice(panel, "concepts 缺失；点「添加概念」会创建它。", "warn")
    elif not isinstance(concepts, dict):
        notice(
            panel,
            f"concepts 不是对象（实际是 {type_name(concepts)}），表单无法编辑；请在源码预览中修正。",
            "error",
        )
        return
    else:
        for name in list(concepts.keys()):
            _render_concept(panel, data, concepts, name, on_change, rebuild)
        if not concepts:
            notice(panel, "concepts 不能为空；请至少添加一个概念。", "error")
    small_button(
        panel,
        "添加概念",
        lambda: _add_concept(data, on_change, rebuild),
        icon="add",
    )


def _render_concept(
    panel: Any,
    data: dict,
    concepts: dict,
    name: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染一个概念卡片。"""
    body = concepts.get(name)
    box = card(panel)
    head = row_box(box)
    title_label(head, "概念名")

    pending = {"value": name}
    text_input(
        head,
        "概念名（建议英文小写；改名后点「重命名」生效）",
        name,
        lambda value: pending.__setitem__("value", value),
    )
    small_button(
        head,
        "重命名",
        lambda: _rename_concept(
            data, concepts, name, pending["value"], on_change, rebuild
        ),
        icon="drive_file_rename_outline",
    )
    small_button(
        head,
        "删除概念",
        lambda: _delete_concept(data, concepts, name, on_change, rebuild),
        icon="delete",
        color="negative",
    )

    if not isinstance(body, dict):
        notice(
            box,
            f"概念 {name} 不是对象（实际是 {type_name(body)}），表单无法编辑其字段。",
            "error",
        )
        return

    unknown = set(body) - {"omw", "hownet"}
    if unknown:
        notice(box, f"含未知字段 {sorted(unknown)}；保存校验会拒绝。", "error")

    _render_omw_roots(box, body, name, on_change, rebuild)
    _render_hownet(box, body, name, on_change)


def _render_omw_roots(
    box: Any,
    body: dict,
    name: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染 ``omw.roots`` 动态行。"""
    omw = body.get("omw")
    if omw is None:
        roots: list[Any] = []
        notice(box, "omw 缺失；添加根词时会创建它。", "warn")
    elif not isinstance(omw, dict):
        notice(
            box,
            f"omw 不是对象（实际是 {type_name(omw)}），表单无法编辑根词。",
            "error",
        )
        return
    else:
        roots, error = read_rows(omw, "roots")
        if error:
            notice(box, error, "error")
            return

    title_label(box, "omw.roots（英文根词，多个根之间是「或」的关系）")
    for index in range(len(roots)):
        _render_root_row(box, roots, index, on_change, rebuild)
    if not roots:
        notice(box, "omw.roots 必须是非空数组；请添加至少一个根词。", "error")
    small_button(
        box,
        "添加根词",
        lambda: _add_root(body, name, on_change, rebuild),
        icon="add",
    )


def _render_root_row(
    box: Any,
    roots: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染一行根词；字符串简写照常显示，编辑后统一写成对象。"""
    item = roots[index]
    row = row_box(box)
    title_label(row, f"#{index + 1}")

    if isinstance(item, str):
        lemma_text = item
        pos_text = "n"
        shorthand = True
    elif isinstance(item, dict):
        raw_lemma = item.get("lemma", "")
        raw_pos = item.get("pos", "n")
        lemma_text = raw_lemma if isinstance(raw_lemma, str) else ""
        pos_text = raw_pos if isinstance(raw_pos, str) and raw_pos else "n"
        shorthand = False
        unknown = set(item) - {"lemma", "pos"}
        if unknown:
            notice(row, f"根词含未知字段 {sorted(unknown)}；保存校验会拒绝。", "error")
    else:
        notice(
            row,
            f"roots[{index}] 既不是字符串也不是对象（实际是 {type_name(item)}）；"
            "可以删除后重新添加。",
            "error",
        )
        small_button(
            row,
            "删除",
            lambda: _delete_root(roots, index, on_change, rebuild),
            icon="delete",
            color="negative",
        )
        return

    state = {"lemma": lemma_text, "pos": pos_text}

    def set_lemma(value: str) -> None:
        state["lemma"] = value
        _replace_root(roots, index, state)
        on_change()

    def set_pos(value: Any) -> None:
        state["pos"] = value or "n"
        _replace_root(roots, index, state)
        on_change()

    text_input(row, "lemma（英文词元）", lemma_text, set_lemma)
    choice_select(row, "pos（词性）", pos_text, ROOT_POS_OPTIONS, set_pos)
    small_button(
        row,
        "删除",
        lambda: _delete_root(roots, index, on_change, rebuild),
        icon="delete",
        color="negative",
    )
    if shorthand:
        notice(row, "当前是字符串简写；编辑后会统一写成 {lemma, pos} 对象。", "info")
    if not lemma_text:
        notice(row, "lemma 不能为空。", "error")
    if pos_text not in ROOT_POS_OPTIONS:
        notice(row, f"pos 当前值 {pos_text!r} 不在 n/v/a/r/s 中；编辑后会改成所选值。", "warn")


def _render_hownet(
    box: Any,
    body: dict,
    name: str,
    on_change: Callable[[], None],
) -> None:
    """渲染 ``hownet.roots`` 文本域；为空时删除 ``hownet`` 键。"""
    hownet = body.get("hownet")
    if hownet is not None and not isinstance(hownet, dict):
        notice(
            box,
            f"hownet 不是对象（实际是 {type_name(hownet)}），表单按空显示；"
            "编辑后会被写成对象。",
            "error",
        )
        return
    values = as_str_list(hownet.get("roots")) if isinstance(hownet, dict) else []

    def set_hownet(new_values: list[str]) -> None:
        if not new_values:
            body.pop("hownet", None)
            on_change()
            return
        target = writable_mapping(body, "hownet")
        if target is None:
            notify(f"概念 {name} 的 hownet 不是对象，无法写入。", "negative")
            return
        target["roots"] = list(new_values)
        on_change()

    string_list_area(
        box,
        "hownet.roots（每行一项，可省略）",
        values,
        set_hownet,
        hint="清空后删除 hownet 键；当前语义闸门只用 omw.roots 判断。",
    )


# ---------------------------------------------------------------------------
# 角色
# ---------------------------------------------------------------------------


def _render_roles(
    root: Any,
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """渲染 figure/ground/event 三张固定卡片。"""
    roles = data.get("roles")
    panel = section(root, "角色 roles（figure / ground / event）")
    if roles is None:
        notice(panel, "roles 缺失；保存校验会拒绝，点「创建 roles」可补一个关闭的 figure。", "error")
        small_button(
            panel,
            "创建 roles（含 figure）",
            lambda: _create_roles(data, on_change, rebuild),
            icon="add",
        )
        return
    if not isinstance(roles, dict):
        notice(
            panel,
            f"roles 不是对象（实际是 {type_name(roles)}），表单无法编辑；请在源码预览中修正。",
            "error",
        )
        return

    unknown = set(roles) - set(ROLE_NAMES)
    if unknown:
        notice(panel, f"roles 含未知角色 {sorted(unknown)}；保存校验会拒绝。", "error")

    concepts = data.get("concepts")
    concept_names = list(concepts.keys()) if isinstance(concepts, dict) else []
    for name in ROLE_NAMES:
        _render_role(panel, data, roles, name, concept_names, on_change)


def _render_role(
    panel: Any,
    data: dict,
    roles: dict,
    name: str,
    concept_names: list[str],
    on_change: Callable[[], None],
) -> None:
    """渲染一个角色卡片。"""
    role = roles.get(name)
    declared = isinstance(role, dict)
    box = card(panel)
    head = row_box(box)
    title_label(head, name)

    raw_enabled = role.get("enabled", True) if declared else False
    enabled = raw_enabled if isinstance(raw_enabled, bool) else True

    ok_label = notice(box, "", "ok")
    bad_label = notice(box, "", "error")

    def refresh_hint() -> None:
        if ok_label.is_deleted or bad_label.is_deleted:
            return
        text, is_ok = _role_hint(data, roles, name)
        ok_label.set_text(text)
        bad_label.set_text("" if is_ok else text)
        ok_label.set_visibility(is_ok)
        bad_label.set_visibility(not is_ok)

    fields: list[Any] = []

    def set_enabled(value: bool) -> None:
        target = _writable_role(roles, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        target["enabled"] = bool(value)
        for element in fields:
            if element.is_deleted:
                continue
            if value:
                element.enable()
            else:
                element.disable()
        refresh_hint()
        on_change()

    toggle(head, "启用语义检查（enabled）", enabled, set_enabled)

    fields_box = row_box(box)

    def set_any_of(values: list[str]) -> None:
        target = _writable_role(roles, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        target["any_of"] = list(values)
        refresh_hint()
        on_change()

    def set_skip_upos(values: list[str]) -> None:
        target = _writable_role(roles, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        target["skip_upos"] = list(values)
        refresh_hint()
        on_change()

    def set_oov(value: Any) -> None:
        target = _writable_role(roles, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        target["oov"] = value
        refresh_hint()
        on_change()

    def set_pos(value: Any) -> None:
        target = _writable_role(roles, name)
        if target is None:
            notify(f"roles.{name} 不是对象，无法写入。", "negative")
            return
        target["pos"] = value
        refresh_hint()
        on_change()

    has_skip = declared and "skip_upos" in role
    has_oov = declared and "oov" in role
    has_pos = declared and "pos" in role

    fields.append(
        multi_select(
            fields_box,
            "any_of（引用 concepts 里的概念名）",
            as_str_list(role.get("any_of")) if declared else [],
            concept_names,
            set_any_of,
        )
    )
    fields.append(
        tags_select(
            fields_box,
            "skip_upos（跳过校验的句法词性）",
            as_str_list(role.get("skip_upos")) if has_skip else list(DEFAULT_SKIP_UPOS),
            UPOS_TAGS,
            set_skip_upos,
            hint=None if has_skip else "当前未填写，按默认 PROPN、PRON 处理。",
        )
    )
    fields.append(
        choice_select(
            fields_box,
            "oov（查不到词条时）",
            role.get("oov", "uncertain") if declared else "uncertain",
            OOV_OPTIONS,
            set_oov,
            hint=None if has_oov else "当前未填写，按默认 uncertain 处理。",
        )
    )
    fields.append(
        choice_select(
            fields_box,
            "pos（待查词词性）",
            role.get("pos", "n") if declared else "n",
            ROOT_POS_OPTIONS,
            set_pos,
            none_label="不限（null）",
            hint=None if has_pos else "当前未填写，按默认 n 处理。",
        )
    )

    if not enabled:
        for element in fields:
            element.disable()

    if declared:
        unknown = set(role) - {"enabled", "any_of", "skip_upos", "oov", "pos"}
        if unknown:
            notice(box, f"含未知字段 {sorted(unknown)}；保存校验会拒绝。", "error")
        if not isinstance(raw_enabled, bool):
            notice(box, f"enabled 不是布尔值（实际是 {type_name(raw_enabled)}）。", "error")
    refresh_hint()


# ---------------------------------------------------------------------------
# 提示
# ---------------------------------------------------------------------------


def _role_hint(data: dict, roles: dict, name: str) -> tuple[str, bool]:
    """返回某个角色当前状态的提示文字与是否通过。"""
    role = roles.get(name)
    concepts = data.get("concepts")
    defined = set(concepts.keys()) if isinstance(concepts, dict) else set()
    if not isinstance(role, dict):
        if name == "figure":
            return "roles 必须声明 figure；打开开关或修改任一字段即可创建。", False
        return "该角色未声明；打开开关或修改任一字段即可创建。", True

    enabled = role.get("enabled", True)
    any_of = as_str_list(role.get("any_of"))
    problems: list[str] = []
    if enabled and not any_of:
        problems.append("已启用但没有引用任何概念")
    missing = [item for item in any_of if item not in defined]
    if missing:
        problems.append(f"any_of 引用了未定义概念 {missing}")
    if problems:
        return "；".join(problems) + "（保存时校验会拦）。", False
    if not enabled:
        return "已关闭：该角色不参与语义检查，已有字段保留。", True
    return f"已启用，引用概念：{'、'.join(any_of)}。", True


# ---------------------------------------------------------------------------
# 写回
# ---------------------------------------------------------------------------

def _writable_role(roles: dict, name: str) -> dict | None:
    """返回可写的 ``roles[name]``；缺失时创建，类型不对时返回 ``None``。"""
    role = roles.get(name)
    if role is None:
        roles[name] = {}
        return roles[name]
    return role if isinstance(role, dict) else None


def _replace_root(roots: list, index: int, state: dict) -> None:
    """把一行根词统一写成 ``{lemma, pos}`` 对象。"""
    roots[index] = {"lemma": state["lemma"], "pos": state["pos"]}


def _add_root(
    body: dict,
    name: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """追加一个空根词（需要用户补 lemma）。"""
    omw = writable_mapping(body, "omw")
    if omw is None:
        notify(f"概念 {name} 的 omw 不是对象，无法添加根词。", "negative")
        return
    roots = writable_rows(omw, "roots")
    if roots is None:
        notify(f"概念 {name} 的 omw.roots 不是数组，无法添加。", "negative")
        return
    roots.append({"lemma": "", "pos": "n"})
    rebuild()
    on_change()


def _delete_root(
    roots: list,
    index: int,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """删除一行根词。"""
    if 0 <= index < len(roots):
        roots.pop(index)
        rebuild()
        on_change()


def _add_concept(
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """添加一个新概念（需要用户补 lemma）。"""
    concepts = writable_mapping(data, "concepts")
    if concepts is None:
        notify("concepts 不是对象，无法添加概念。", "negative")
        return
    name = unique_id("new_concept", concepts.keys())
    concepts[name] = {"omw": {"roots": [{"lemma": "", "pos": "n"}]}}
    rebuild()
    on_change()


def _rename_concept(
    data: dict,
    concepts: dict,
    old: str,
    new_raw: Any,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """重命名概念，并同步更新所有 ``roles.*.any_of`` 引用。"""
    new = str(new_raw or "").strip()
    if not new:
        notify("概念名不能为空。", "negative")
        return
    if new == old:
        return
    if new in concepts:
        notify(f"已存在同名概念：{new}", "negative")
        return
    items = [(new if key == old else key, value) for key, value in concepts.items()]
    concepts.clear()
    concepts.update(items)
    roles = data.get("roles")
    if isinstance(roles, dict):
        for role in roles.values():
            if not isinstance(role, dict):
                continue
            any_of = role.get("any_of")
            if isinstance(any_of, str) and any_of == old:
                role["any_of"] = new
            elif isinstance(any_of, list):
                role["any_of"] = [new if item == old else item for item in any_of]
    rebuild()
    on_change()


def _delete_concept(
    data: dict,
    concepts: dict,
    name: str,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """删除概念；仍被 ``roles.*.any_of`` 引用时阻止并提示。"""
    roles = data.get("roles")
    referencing: list[str] = []
    if isinstance(roles, dict):
        for role_name, role in roles.items():
            if not isinstance(role, dict):
                continue
            any_of = role.get("any_of")
            if (isinstance(any_of, str) and any_of == name) or (
                isinstance(any_of, list) and name in any_of
            ):
                referencing.append(str(role_name))
    if referencing:
        notify(
            f"概念 {name} 仍被 roles.{'、'.join(referencing)} 的 any_of 引用，不能删除；"
            "请先取消引用。",
            "negative",
        )
        return
    concepts.pop(name, None)
    rebuild()
    on_change()


def _create_roles(
    data: dict,
    on_change: Callable[[], None],
    rebuild: Callable[[], None],
) -> None:
    """创建 ``roles``，并补一个关闭的 figure（加载器要求必须声明 figure）。"""
    data["roles"] = {"figure": {"enabled": False}}
    rebuild()
    on_change()
