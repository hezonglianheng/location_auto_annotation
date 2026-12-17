# encoding: utf8
"""三类 JSON5 表单编辑器的通用助手。

约束与约定：

- 只使用 NiceGUI 浏览器组件与 Python 标准库，不使用任何平台特有 API；
- 表单只原地修改传入的 ``data``，不读写文件、不调用系统命令；
- 控件优先用下拉/多选/开关/数字输入，尽量不让用户手写 JSON；
- 文本输入的逐字修改只写数据、不重建界面；结构性修改（增删行、上移/下移、
  重命名）由各编辑器自行重建界面，避免输入焦点丢失。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from nicegui import ui

ValueCallback = Callable[[Any], None]
"""控件回调：收到规整后的新值。"""

NONE_KEY = "__none__"
"""下拉里表示「无 / null」的内部键。"""

BACKEND_NAMES: tuple[str, ...] = ("stanza", "spacy")
"""规则与分词修正支持的后端。"""

UPOS_TAGS: tuple[str, ...] = (
    "NOUN",
    "PROPN",
    "PRON",
    "VERB",
    "ADJ",
    "ADV",
    "ADP",
    "AUX",
    "CCONJ",
    "SCONJ",
    "DET",
    "NUM",
    "PART",
    "PUNCT",
    "SYM",
    "INTJ",
    "X",
)
"""UD 粗粒度词性候选（只是候选，不是白名单）。"""

XPOS_TAGS: tuple[str, ...] = (
    "NN",
    "NR",
    "NT",
    "VV",
    "VA",
    "VC",
    "VE",
    "PN",
    "LC",
    "AD",
    "AS",
    "BA",
    "CC",
    "CD",
    "DEC",
    "DEG",
    "DER",
    "DEV",
    "DT",
    "JJ",
    "M",
    "OD",
    "ON",
    "P",
    "PU",
    "SB",
    "SP",
    "X",
)
"""中文常见 XPOS 候选（CTB 风格；只是候选，不是白名单）。"""

DEP_TAGS: tuple[str, ...] = (
    "nsubj",
    "nsubj:pass",
    "obj",
    "dobj",
    "iobj",
    "obl",
    "obl:patient",
    "nmod",
    "nmod:poss",
    "amod",
    "advmod",
    "det",
    "nummod",
    "compound",
    "compound:dir",
    "compound:ext",
    "case",
    "case:loc",
    "acl:relcl",
    "advcl",
    "ccomp",
    "xcomp",
    "conj",
    "cc",
    "mark",
    "aux",
    "aux:pass",
    "cop",
    "root",
    "ROOT",
    "punct",
    "dep",
    "name",
    "neg",
)
"""常见依存关系标签候选（只是候选，不是白名单）。"""

REL_OPS: tuple[str, ...] = (
    "<",
    ">",
    "<<",
    ">>",
    ".",
    ".*",
    ";",
    ";*",
    "$+",
    "$-",
    "$++",
    "$--",
    ">+",
    ">-",
    ">++",
    ">--",
    "<+",
    "<-",
    "<++",
    "<--",
)
"""spaCy DependencyMatcher 支持的 REL_OP 全表。"""

_SELECT_PARAMS = frozenset(inspect.signature(ui.select.__init__).parameters)
SELECT_SUPPORTS_TAGS = {"multiple", "with_input", "new_value_mode"} <= _SELECT_PARAMS
"""当前 NiceGUI 的 ``ui.select`` 是否支持「多选 + 输入 + 新增值」。"""

_ROOT_ATTR = "_config_editor_form_roots"
"""挂在容器元素上的属性名：记录本编辑器上一次创建的根节点。"""

_NOTICE_KINDS = frozenset({"info", "ok", "warn", "error"})


# ---------------------------------------------------------------------------
# 元素生命周期
# ---------------------------------------------------------------------------


def safe_delete(element: Any) -> None:
    """删除元素；元素已删除或已脱离父节点时静默忽略。"""
    if element is None:
        return
    try:
        if element.is_deleted:
            return
        element.delete()
    except Exception:  # noqa: BLE001, S110 —— 清理路径不允许抛出，避免界面卡死
        pass


def form_root(container: Any, name: str) -> Any:
    """在容器内创建本编辑器的根节点并返回。

    同一容器重复渲染（例如主框架刷新表单）时，先删除上一次留下的根节点，
    避免出现两份控件。
    """
    roots = getattr(container, _ROOT_ATTR, None)
    if not isinstance(roots, dict):
        roots = {}
        try:
            setattr(container, _ROOT_ATTR, roots)
        except Exception:  # noqa: BLE001 —— 容器不支持挂属性时退化为不做清理
            roots = {}
    safe_delete(roots.get(name))
    with container:
        root = ui.column().classes("w-full gap-4")
    roots[name] = root
    return root


def notify(message: str, kind: str = "warning") -> None:
    """在浏览器顶部弹出一条提示；失败时静默忽略。"""
    try:
        ui.notify(message, type=kind, position="top", multi_line=True, close_button=True)
    except Exception:  # noqa: BLE001, S110 —— 提示失败不应影响数据修改
        pass


# ---------------------------------------------------------------------------
# 容器与文字
# ---------------------------------------------------------------------------


def section(
    container: Any,
    title: str,
    *,
    value: bool = True,
    caption: str | None = None,
    icon: str | None = None,
) -> Any:
    """在容器内创建可折叠分区（``ui.expansion``），返回它供调用方继续放控件。"""
    with container:
        panel = ui.expansion(title, caption=caption, icon=icon, value=value).classes(
            "w-full ce-form-section"
        )
    return panel


def card(container: Any) -> Any:
    """在容器内创建一张卡片并返回。"""
    with container:
        element = ui.card().classes("w-full gap-3 ce-field-card")
        element.props("flat bordered")
    return element


def row_box(container: Any, *, wrap: bool = True) -> Any:
    """在容器内创建一行（横向排列）并返回。"""
    with container:
        element = ui.row(wrap=wrap).classes("w-full items-center gap-2")
    return element


def notice(container: Any, text: str, kind: str = "info") -> Any:
    """显示一行提示文字；返回标签元素，便于后续更新文本。"""
    tone = kind if kind in _NOTICE_KINDS else "info"
    with container:
        label = ui.label(text).classes(f"text-caption ce-notice ce-notice-{tone}")
    return label


def title_label(container: Any, text: str) -> Any:
    """显示一行加粗小标题。"""
    with container:
        label = ui.label(text).classes("text-subtitle2 ce-field-title")
    return label


def small_button(
    container: Any,
    text: str,
    on_click: Callable[[], None],
    *,
    icon: str | None = None,
    disabled: bool = False,
    color: str | None = None,
    tooltip: str | None = None,
) -> Any:
    """创建一个小号扁平按钮；``disabled`` 为真时禁用按钮，回调内部同样会做边界判断。"""
    with container:
        button = ui.button(text, on_click=on_click, icon=icon, color=color or "primary")
        button.props("flat dense")
        if disabled:
            button.disable()
        if tooltip:
            button.tooltip(tooltip)
    return button


# ---------------------------------------------------------------------------
# 值规整
# ---------------------------------------------------------------------------


def normalize_tags(values: Any) -> list[str]:
    """把多选/文本输入的结果规整成去重、去空白的字符串列表。"""
    result: list[str] = []
    if isinstance(values, str):
        values = [values]
    for item in values or []:
        if item is None:
            continue
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


def parse_list_text(text: Any) -> list[str]:
    """把逗号/换行/空白分隔的文本拆成去重标签列表。"""
    return normalize_tags(parse_segments(text))


def parse_segments(text: Any) -> list[str]:
    """把逗号/换行/空白分隔的文本拆成有序片段；保留重复项与顺序。"""
    normalized = str(text or "")
    for separator in ("，", ";", "；", "|", "\r\n", "\n", "\r", "\t", " "):
        normalized = normalized.replace(separator, ",")
    return [part.strip() for part in normalized.split(",") if part.strip()]


def parse_lines(text: Any) -> list[str]:
    """把每行一项的文本拆成列表；去空白、丢弃空行，保留重复项与顺序。"""
    return [line.strip() for line in str(text or "").splitlines() if line.strip()]


def as_str_list(value: Any) -> list[str]:
    """把「字符串或字符串数组」规整成字符串列表（与加载器口径一致）。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def merge_options(options: Iterable[Any], values: Iterable[Any]) -> list[str]:
    """合并候选与当前值：保持候选顺序，并把不在候选里的当前值追加到末尾。"""
    merged: list[str] = []
    for item in list(options or []) + list(values or []):
        text = str(item)
        if text not in merged:
            merged.append(text)
    return merged


def unique_id(prefix: str, existing: Iterable[Any]) -> str:
    """生成不与 ``existing`` 冲突的唯一 id：``prefix``、``prefix_2``、``prefix_3``……"""
    taken = {str(item) for item in existing}
    if prefix not in taken:
        return prefix
    index = 2
    while f"{prefix}_{index}" in taken:
        index += 1
    return f"{prefix}_{index}"


def move_item(items: list[Any], index: int, delta: int) -> bool:
    """在列表中把 ``index`` 处的元素移动 ``delta`` 位；成功返回 True。"""
    target = index + delta
    if index < 0 or index >= len(items) or target < 0 or target >= len(items):
        return False
    item = items.pop(index)
    items.insert(target, item)
    return True


# ---------------------------------------------------------------------------
# 读写 data 的小工具
# ---------------------------------------------------------------------------


def read_rows(parent: Any, key: str) -> tuple[list[Any] | None, str | None]:
    """读取 ``parent[key]`` 数组；返回 ``(列表, 错误信息)``。

    键缺失时返回空列表（不写回）；类型不对时返回 ``None`` 与错误信息，
    由调用方提示用户去源码预览里修正，表单绝不覆盖原值。
    """
    if not isinstance(parent, dict):
        return None, f"{key} 的父节点不是对象，表单无法编辑。"
    if key not in parent:
        return [], None
    value = parent[key]
    if isinstance(value, list):
        return value, None
    return None, f"{key} 不是数组（实际是 {type(value).__name__}），表单无法编辑。"


def writable_rows(parent: Any, key: str) -> list[Any] | None:
    """返回可追加的 ``parent[key]`` 列表；键缺失时创建，类型不对时返回 ``None``。"""
    if not isinstance(parent, dict):
        return None
    if key not in parent:
        parent[key] = []
        return parent[key]
    value = parent[key]
    return value if isinstance(value, list) else None


def writable_mapping(parent: Any, key: str) -> dict[str, Any] | None:
    """返回可写的 ``parent[key]`` 对象；键缺失时创建，类型不对时返回 ``None``。"""
    if not isinstance(parent, dict):
        return None
    if key not in parent:
        parent[key] = {}
        return parent[key]
    value = parent[key]
    return value if isinstance(value, dict) else None


def type_name(value: Any) -> str:
    """返回用于提示的类型名。"""
    return type(value).__name__


# ---------------------------------------------------------------------------
# RIGHT_ATTRS 读写
# ---------------------------------------------------------------------------


def attr_shape(attrs: Any, key: str) -> str:
    """判断 ``RIGHT_ATTRS[key]`` 的写法：missing/single/IN/NOT_IN/REGEX/list/other。"""
    if not isinstance(attrs, dict) or key not in attrs:
        return "missing"
    value = attrs[key]
    if isinstance(value, str):
        return "single"
    if isinstance(value, dict):
        for operator in ("IN", "NOT_IN", "REGEX"):
            if operator in value:
                return operator
        return "other"
    if isinstance(value, (list, tuple)):
        return "list"
    return "other"


def attr_values(attrs: Any, key: str) -> list[str]:
    """读取 ``RIGHT_ATTRS[key]`` 的候选值；单值字符串与 IN/NOT_IN 集合都展开成列表。"""
    if not isinstance(attrs, dict) or key not in attrs:
        return []
    value = attrs[key]
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        for operator in ("IN", "NOT_IN"):
            raw = value.get(operator)
            if isinstance(raw, str):
                return [raw]
            if isinstance(raw, (list, tuple)):
                return [item for item in raw if isinstance(item, str)]
        return []
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def set_attr_values(attrs: dict[str, Any], key: str, values: Sequence[str]) -> None:
    """写回 ``RIGHT_ATTRS[key]``：单值写字符串，多值写 ``{"IN": [...]}``，空则删除该键。

    只动 ``key`` 这一个键；ORTH/LEMMA 等其他键（含未知键）原样保留。
    """
    items = [str(item) for item in values if str(item)]
    if not items:
        attrs.pop(key, None)
        return
    attrs[key] = items[0] if len(items) == 1 else {"IN": items}


# ---------------------------------------------------------------------------
# 控件
# ---------------------------------------------------------------------------


def tags_select(
    container: Any,
    label: str,
    values: Any,
    options: Iterable[Any],
    on_change: ValueCallback,
    *,
    hint: str | None = None,
) -> Any:
    """多选标签控件；``on_change`` 收到新的 ``list[str]``。

    优先用 ``ui.select(multiple=True, with_input=True, new_value_mode='add-unique')``；
    当前 NiceGUI 不支持这些参数时退回逗号分隔的文本框。
    """
    current = normalize_tags(values)
    merged = merge_options(options, current)
    with container:
        if SELECT_SUPPORTS_TAGS:

            def handle(event: Any) -> None:
                on_change(normalize_tags(event.value))

            element = ui.select(
                merged,
                label=label,
                value=current,
                multiple=True,
                with_input=True,
                new_value_mode="add-unique",
                on_change=handle,
            )
        else:

            def handle_text(event: Any) -> None:
                on_change(parse_list_text(event.value))

            element = ui.input(
                label=label,
                value=", ".join(current),
                on_change=handle_text,
            )
        element.props("outlined dense")
        element.classes("w-full")
        if hint:
            ui.label(hint).classes("text-caption text-grey-7 ce-hint")
    return element


def multi_select(
    container: Any,
    label: str,
    values: Any,
    options: Iterable[Any],
    on_change: ValueCallback,
    *,
    hint: str | None = None,
) -> Any:
    """固定候选的多选下拉（不允许输入新值）；``on_change`` 收到新的 ``list[str]``。"""
    current = normalize_tags(values)
    merged = merge_options(options, current)
    with container:
        element = ui.select(
            merged,
            label=label,
            value=current,
            multiple=True,
            on_change=lambda event: on_change(normalize_tags(event.value)),
        )
        element.props("outlined dense")
        element.classes("w-full")
        if hint:
            ui.label(hint).classes("text-caption text-grey-7 ce-hint")
    return element


def choice_select(
    container: Any,
    label: str,
    value: Any,
    options: Iterable[Any],
    on_change: ValueCallback,
    *,
    none_label: str | None = None,
    hint: str | None = None,
) -> Any:
    """单选下拉；``on_change`` 收到新的字符串，或 ``None``（选中「无」时）。

    ``none_label`` 不为 None 时额外提供一个「无」选项；当前值不在候选里时
    会临时并入候选，避免控件因非法初值报错。
    """
    keys = [str(item) for item in options]
    if none_label is not None and NONE_KEY not in keys:
        keys.insert(0, NONE_KEY)
    if value is None and none_label is None:
        current: str | None = None
        merged = merge_options(keys, [])
    else:
        current = NONE_KEY if value is None else str(value)
        merged = merge_options(keys, [current])
    option_map = {key: (none_label if key == NONE_KEY and none_label else key) for key in merged}

    def handle(event: Any) -> None:
        new_value = event.value
        on_change(None if new_value in (None, NONE_KEY) else str(new_value))

    with container:
        element = ui.select(option_map, label=label, value=current, on_change=handle)
        element.props("outlined dense")
        element.classes("w-full")
        if hint:
            ui.label(hint).classes("text-caption text-grey-7 ce-hint")
    return element


def text_input(
    container: Any,
    label: str,
    value: Any,
    on_change: ValueCallback,
    *,
    hint: str | None = None,
    placeholder: str | None = None,
) -> Any:
    """单行文本框；``on_change`` 收到新的字符串。"""
    current = "" if value is None else str(value)

    def handle(event: Any) -> None:
        on_change("" if event.value is None else str(event.value))

    with container:
        element = ui.input(label=label, value=current, placeholder=placeholder, on_change=handle)
        element.props("outlined dense")
        element.classes("w-full")
        if hint:
            ui.label(hint).classes("text-caption text-grey-7 ce-hint")
    return element


def toggle(
    container: Any,
    label: str,
    value: Any,
    on_change: ValueCallback,
    *,
    hint: str | None = None,
) -> Any:
    """开关；``on_change`` 收到新的布尔值。"""
    with container:
        element = ui.switch(label, value=bool(value), on_change=lambda event: on_change(bool(event.value)))
        if hint:
            ui.label(hint).classes("text-caption text-grey-7 ce-hint")
    return element


def number_input(
    container: Any,
    label: str,
    value: Any,
    on_change: ValueCallback,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    precision: int = 0,
    step: float = 1,
    hint: str | None = None,
) -> Any:
    """数字输入；``on_change`` 收到 ``float | None``。"""
    with container:
        element = ui.number(
            label=label,
            value=value,
            min=minimum,
            max=maximum,
            precision=precision,
            step=step,
            on_change=lambda event: on_change(event.value),
        )
        element.props("outlined dense")
        element.classes("w-full")
        if hint:
            ui.label(hint).classes("text-caption text-grey-7 ce-hint")
    return element


def string_list_area(
    container: Any,
    label: str,
    values: Any,
    on_change: ValueCallback,
    *,
    hint: str | None = None,
    placeholder: str | None = None,
) -> Any:
    """每行一项的文本域；``on_change`` 收到新的 ``list[str]``。"""
    current = as_str_list(values)

    def handle(event: Any) -> None:
        on_change(parse_lines(event.value))

    with container:
        element = ui.textarea(
            label=label,
            value="\n".join(current),
            placeholder=placeholder,
            on_change=handle,
        )
        element.props("outlined dense")
        element.classes("w-full")
        if hint:
            ui.label(hint).classes("text-caption text-grey-7 ce-hint")
    return element
