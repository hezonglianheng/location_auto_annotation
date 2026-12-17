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

本模块只保留公开入口 :func:`render_dependency`；表单主体、pattern、roles 与数据
模型分别拆分到 ``dependency_rules`` / ``dependency_pattern`` / ``dependency_roles`` /
``dependency_model``，并在此重新导出既有内部名称以兼容旧调用。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from config_editor.ui.dependency_model import (  # noqa: F401
    ANCHOR_ID,
    ATTR_KEYS,
    ATTR_OPTIONS,
    ROLE_NAMES,
    SPAN_MODES,
    _add_backend,
    _add_node,
    _add_rule,
    _add_variant,
    _collapsible,
    _delete_item,
    _delete_node,
    _item_identity,
    _move_item,
    _move_node,
    _new_rule,
    _new_variant,
    _node_ids,
    _pattern_order_problems,
    _rename_node,
    _rule_state_key,
    _variant_problems,
    _variant_state_key,
    _write_id,
    _write_relation,
    _writable_attrs,
    _writable_role,
)
from config_editor.ui.dependency_pattern import (  # noqa: F401
    _render_attrs,
    _render_node,
    _render_node_actions,
    _render_pattern,
)
from config_editor.ui.dependency_roles import (  # noqa: F401
    _render_role,
    _render_roles,
)
from config_editor.ui.dependency_rules import (  # noqa: F401
    _render_anchors,
    _render_backend,
    _render_backends,
    _render_body,
    _render_broken_item,
    _render_item_actions,
    _render_rule,
    _render_variant,
)
from config_editor.ui.forms_common import form_root, notice

__all__ = ["render_dependency"]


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
            container._config_editor_dependency_state = state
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
