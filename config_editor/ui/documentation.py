# encoding: utf8
"""说明文档入口：把配置类型映射到 ``resource/editor_instruction`` 下的静态 HTML。

说明文档在独立的浏览器标签页中打开，不再把 Markdown 内嵌到表单里。文档缺失或
本地静态资源不可用时只显示明确提示，不影响表单编辑与保存。
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "DOCUMENTATION_BY_KIND",
    "documentation_filename",
    "documentation_path",
    "documentation_relative_path",
    "documentation_url",
]

DOCUMENTATION_DIR = "editor_instruction"
"""说明文档在 ``resource/`` 下的子目录名。"""

DOCUMENTATION_BY_KIND: dict[str, str] = {
    "dependency": "dependency_rules.html",
    "lexeme": "role_lexeme.html",
}
"""配置类型（``FileKey.kind``）到说明 HTML 文件名的映射。"""


def documentation_filename(kind: str) -> str | None:
    """返回配置类型对应的说明 HTML 文件名；没有说明时返回 ``None``。"""
    return DOCUMENTATION_BY_KIND.get(kind)


def documentation_relative_path(kind: str) -> str | None:
    """返回相对项目根的说明文件路径（正斜杠）；没有说明时返回 ``None``。"""
    filename = documentation_filename(kind)
    if filename is None:
        return None
    return f"resource/{DOCUMENTATION_DIR}/{filename}"


def documentation_path(project_root: str | Path, kind: str) -> Path | None:
    """返回说明 HTML 在磁盘上的路径；配置类型没有说明时返回 ``None``。"""
    relative = documentation_relative_path(kind)
    if relative is None:
        return None
    return Path(project_root) / relative


def documentation_url(kind: str) -> str | None:
    """返回说明 HTML 的本地静态 URL；配置类型没有说明时返回 ``None``。"""
    filename = documentation_filename(kind)
    if filename is None:
        return None
    return f"/resource/{DOCUMENTATION_DIR}/{filename}"
