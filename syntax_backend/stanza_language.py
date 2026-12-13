# encoding: utf8
"""Stanza 模型清单与语言代码校验。

Stanza 的 ``resources.json`` 用 ``alias`` 表示语言别名（如 ``zh -> zh-hans``），
并记录每种语言可用的 package 及 package 内各 processor 对应的模型。本模块在
真正加载/下载模型前先做只读校验，避免把语言写错后才在流水线深处报错。

模块导入保持轻量：默认的联网获取函数在函数内部才导入 ``stanza``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from syntax_backend.language_errors import ModelLanguageMismatch
from syntax_backend.model_downloads import STANZA_PROCESSORS

__all__ = [
    "STANZA_PROCESSORS",
    "check_language",
    "load_resources",
    "resolve_language",
]

_RESOURCES_FILENAME = "resources.json"
"""Stanza 模型清单文件名（位于模型根目录）。"""

_LANGUAGE_LIST_LIMIT = 24
"""错误信息中最多直接列出的语言数量，超出后只显示总数。"""


def load_resources(
    model_dir: str | Path,
    *,
    allow_fetch: bool = True,
    fetch: Any | None = None,
) -> dict:
    """读取 ``<model_dir>/resources.json``，缺失时按需联网获取。

    - 文件存在：直接读取；
    - 文件缺失且 ``allow_fetch=False``：抛 :class:`ModelLanguageMismatch`，
      因为无法确认模型语言；
    - 文件缺失且 ``allow_fetch=True``：调用 ``fetch(model_dir)`` 获取清单。
      ``fetch`` 可以返回清单字典，也可以写入文件后返回 ``None``；未注入时用
      ``stanza.resources.common`` 的官方下载/读取函数。获取失败统一抛
      :class:`ModelLanguageMismatch`，原始异常保留为 ``__cause__``。
    """
    root = Path(model_dir).expanduser()
    path = root / _RESOURCES_FILENAME
    if path.is_file():
        return _read_resources(path)

    if not allow_fetch:
        raise ModelLanguageMismatch(
            f"Stanza 模型清单缺失：{path}；无法确认模型语言。"
            "请先运行模型下载脚本生成清单，或允许联网获取。"
        )

    fetcher = fetch if fetch is not None else _download_resources
    try:
        resources = fetcher(root)
    except Exception as exc:  # 统一转换为面向命令行用户的错误
        raise ModelLanguageMismatch(
            f"获取 Stanza 模型清单失败：{path}；无法确认模型语言。"
            f"原因：{type(exc).__name__}: {exc}"
        ) from exc

    if resources is None:
        # 注入的 fetch 可能只负责写文件；此时再按正常路径读一次。
        if path.is_file():
            return _read_resources(path)
        raise ModelLanguageMismatch(
            f"获取 Stanza 模型清单失败：{path} 不存在；无法确认模型语言。"
        )
    return _ensure_mapping(resources, path)


def resolve_language(resources: dict, code: str) -> str | None:
    """沿 ``resources`` 的 alias 链解析语言代码，返回规范语言键。

    大小写与首尾空白不敏感。语言不存在、alias 指向不存在的键或出现 alias
    循环时返回 ``None``。
    """
    if not isinstance(resources, dict):
        return None
    normalized = str(code or "").strip().lower()
    if not normalized:
        return None

    # 清单键理论上都是小写，这里仍做一次规范化查找，兼容手工维护的清单。
    lookup = {str(key).strip().lower(): key for key in resources}
    seen: set[str] = set()
    current = normalized
    while True:
        if current in seen:
            # alias 循环：直接判为不可解析，避免调用方死循环。
            return None
        seen.add(current)
        actual_key = lookup.get(current)
        if actual_key is None:
            return None
        entry = resources[actual_key]
        if not isinstance(entry, dict):
            return None
        alias = entry.get("alias")
        if alias is None or not str(alias).strip():
            return str(actual_key).strip()
        current = str(alias).strip().lower()


def check_language(
    expected: str,
    requested: str | None = None,
    *,
    model_dir: str | Path,
    package: str = "default",
    processors: tuple[str, ...] = STANZA_PROCESSORS,
    allow_fetch: bool = True,
    fetch: Any | None = None,
) -> str:
    """校验请求的 Stanza 语言代码是否被清单支持，并返回规范代码。

    ``expected`` 是项目配置中要求分析的语言，``requested`` 是本次实际要加载的
    语言（默认与 ``expected`` 相同）。两者都会先解析 alias，再要求一致；随后
    检查语言下存在指定 package，且该 package 覆盖所有 ``processors``。

    任何一步不满足都抛 :class:`ModelLanguageMismatch`，错误信息面向命令行用户。
    """
    requested_code = expected if requested is None else requested
    resources = load_resources(model_dir, allow_fetch=allow_fetch, fetch=fetch)

    requested_key = resolve_language(resources, requested_code)
    if requested_key is None:
        raise ModelLanguageMismatch(
            f"Stanza 模型清单中没有语言 {requested_code!r}；"
            f"可用语言：{_format_languages(_available_languages(resources))}。"
        )

    expected_key = resolve_language(resources, expected)
    if expected_key is None:
        raise ModelLanguageMismatch(
            f"项目请求的语言 {expected!r} 不在 Stanza 模型清单中；"
            f"可用语言：{_format_languages(_available_languages(resources))}。"
        )

    if requested_key != expected_key:
        raise ModelLanguageMismatch(
            "模型支持的语言与输入语言不一致："
            f"项目期望 {expected!r}（规范化为 {expected_key!r}），"
            f"实际请求 {requested_code!r}（规范化为 {requested_key!r}）。"
        )

    language_entry = resources.get(requested_key)
    if not isinstance(language_entry, dict):
        raise ModelLanguageMismatch(
            f"Stanza 模型清单中语言 {requested_key!r} 的配置格式无法识别。"
        )

    packages = language_entry.get("packages")
    packages = packages if isinstance(packages, dict) else {}
    mapping = packages.get(package)
    mapping = mapping if isinstance(mapping, dict) else {}
    optional = mapping.get("optional")
    optional = optional if isinstance(optional, dict) else {}

    def _provides(processor: str) -> bool:
        # 与 Stanza maintain_processor_list 的解析顺序一致：
        # 1) 命名 package 中的处理器映射；2) optional 映射；
        # 3) 处理器模型表里直接以 package 名指定的共享模型。
        if processor in mapping and processor != "optional":
            return True
        if processor in optional:
            return True
        table = language_entry.get(processor)
        return isinstance(table, dict) and package in table

    available = [processor for processor in processors if _provides(processor)]
    if not available:
        available_packages = sorted(packages)
        raise ModelLanguageMismatch(
            f"Stanza 语言 {requested_key!r} 没有 package {package!r}；"
            f"可用 package：{_format_packages(available_packages)}"
            "（package 也可以直接写处理器模型名，例如 combined_nocharlm）。"
        )

    missing = [processor for processor in processors if processor not in available]
    if missing:
        provide = sorted({*mapping, *optional})
        raise ModelLanguageMismatch(
            f"Stanza 语言 {requested_key!r} 的 package {package!r} "
            f"缺少处理器：{'、'.join(missing)}；"
            f"该 package 提供的处理器：{_format_processors(provide)}。"
        )

    return requested_key


# ----------------------------------------------------------------------
# 内部工具
# ----------------------------------------------------------------------


def _download_resources(model_dir: Path) -> dict:
    """默认联网获取：先下载 ``resources.json``，再读取为字典。

    这里延迟导入 ``stanza``，保证仅导入本模块时不会加载重型依赖。
    """
    from stanza.resources.common import download_resources_json, load_resources_json

    model_dir.mkdir(parents=True, exist_ok=True)
    directory = str(model_dir)
    download_resources_json(model_dir=directory)
    return _ensure_mapping(load_resources_json(directory), model_dir / _RESOURCES_FILENAME)


def _read_resources(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ModelLanguageMismatch(
            f"读取 Stanza 模型清单失败：{path}；原因：{type(exc).__name__}: {exc}"
        ) from exc
    return _ensure_mapping(payload, path)


def _ensure_mapping(payload: Any, path: Path) -> dict:
    if not isinstance(payload, dict):
        raise ModelLanguageMismatch(
            f"Stanza 模型清单格式无法识别（应为 JSON 对象）：{path}"
        )
    return payload


def _available_languages(resources: dict) -> list[str]:
    """列出可直接使用的语言键（排除 alias 键），按字典序排序。"""
    names = [
        str(key)
        for key, entry in resources.items()
        if isinstance(entry, dict) and not entry.get("alias")
    ]
    return sorted(names)


def _format_languages(codes: list[str]) -> str:
    if not codes:
        return "（清单中没有任何语言）"
    shown = "、".join(codes[:_LANGUAGE_LIST_LIMIT])
    if len(codes) > _LANGUAGE_LIST_LIMIT:
        return f"{shown} 等 {len(codes)} 种"
    return shown


def _format_packages(names: list[str]) -> str:
    return "、".join(names) if names else "（无）"


def _format_processors(names: list[str]) -> str:
    return "、".join(names) if names else "（无）"
