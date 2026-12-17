# encoding: utf8
"""加载项目根 ``resource/css`` 下的本地样式（离线可用，不依赖 CDN）。

优先通过 NiceGUI 静态目录挂载 ``/resource`` 后用 ``<link rel="stylesheet">``
引用实际 CSS 文件，浏览器 Network 面板可直接看到请求与状态码；未挂载静态目录
（例如测试中直接构造页面）时回退到 ``ui.add_css`` 内联注入，保证页面仍能渲染。
样式缺失或加载失败会记录日志，但不会拖垮页面。
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

STYLE_FILES: tuple[str, ...] = ("theme.css", "config_editor.css")
"""按顺序加载的本地 CSS 文件；位于 ``<项目根>/resource/css/``。"""

THEME_SCRIPT_RELATIVE = "js/theme.js"
"""本地亮暗主题脚本相对 ``resource/`` 的路径。"""

STATIC_URL_PREFIX = "/resource"
"""本地资源目录挂载到 NiceGUI 应用后的 URL 前缀。"""

_REGISTERED_STATIC_ROOT: Path | None = None
"""已注册为静态资源的 ``resource`` 目录；用于判断能否使用 ``<link>`` 方式。"""


def local_style_paths(root: str | Path) -> list[Path]:
    css_dir = Path(root) / "resource" / "css"
    return [css_dir / name for name in STYLE_FILES]


def local_theme_script_path(root: str | Path) -> Path:
    """返回本地亮暗主题脚本路径 ``<项目根>/resource/js/theme.js``。"""
    return Path(root) / "resource" / THEME_SCRIPT_RELATIVE


def register_resource_static(root: str | Path) -> bool:
    """把项目根下的 ``resource`` 目录挂载为 ``/resource`` 静态资源。

    Returns:
        bool: 挂载成功或此前已挂载同一目录时返回 True。
    """
    global _REGISTERED_STATIC_ROOT

    resource_dir = (Path(root) / "resource").resolve()
    if not resource_dir.is_dir():
        logger.warning("本地样式目录不存在：%s", resource_dir)
        return False
    if _REGISTERED_STATIC_ROOT == resource_dir:
        return True
    try:
        from nicegui import app

        app.add_static_files(STATIC_URL_PREFIX, str(resource_dir))
    except Exception as exc:  # noqa: BLE001 —— 静态资源失败不能拖垮应用
        logger.warning("无法挂载本地样式目录 %s：%s", resource_dir, exc)
        return False
    _REGISTERED_STATIC_ROOT = resource_dir
    return True


def load_local_styles(root: str | Path) -> list[str]:
    """把本地 CSS 注入当前 NiceGUI 页面。

    已挂载 ``/resource`` 时使用 ``<link rel="stylesheet">`` 引用实际文件；
    否则回退到 ``ui.add_css`` 内联注入。任何读取/加载失败都记录日志并跳过。

    Returns:
        list[str]: 实际加载的 CSS 文件名（便于测试/诊断）。
    """
    loaded: list[str] = []
    try:
        from nicegui import ui
    except Exception as exc:  # noqa: BLE001
        logger.warning("无法导入 NiceGUI，本地样式未加载：%s", exc)
        return loaded

    root_path = Path(root)
    static_ready = _is_static_ready(root_path)
    for path in local_style_paths(root):
        try:
            if not path.is_file():
                logger.warning("本地样式文件不存在：%s", path)
                continue
            content = path.read_text(encoding="utf-8-sig")
            if not content.strip():
                logger.warning("本地样式文件为空：%s", path)
                continue
            if static_ready:
                version = path.stat().st_mtime_ns
                ui.add_head_html(
                    f'<link rel="stylesheet" '
                    f'href="{STATIC_URL_PREFIX}/css/{path.name}?v={version}">'
                )
            else:
                ui.add_css(content)
            loaded.append(path.name)
        except Exception as exc:  # noqa: BLE001 —— 样式失败不能拖垮页面
            logger.warning("本地样式加载失败 %s：%s", path, exc)
            continue
    return loaded


def _is_static_ready(root: Path) -> bool:
    """判断 ``root/resource`` 是否已挂载为 ``/resource`` 静态目录。"""
    return (
        _REGISTERED_STATIC_ROOT is not None
        and _REGISTERED_STATIC_ROOT == (root / "resource").resolve()
    )


# 主题脚本注入后，等 NiceGUI 的 emitEvent 可用再把浏览器中保存的主题同步给服务端，
# 这样刷新页面后 CodeMirror 主题与按钮文字也能跟随 localStorage。
_THEME_SYNC_SCRIPT = """\
<script>
(function () {
  var attempts = 0;
  function syncTheme() {
    if (window.ceTheme && typeof window.emitEvent === "function") {
      try {
        window.emitEvent("ce_theme", {dark: window.ceTheme.isDark()});
        return;
      } catch (error) {
        // NiceGUI 尚未完成挂载时继续重试。
      }
    }
    attempts += 1;
    if (attempts < 100) setTimeout(syncTheme, 100);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", syncTheme, {once: true});
  } else {
    syncTheme();
  }
})();
</script>"""


def load_local_theme_script(root: str | Path) -> bool:
    """把本地主题脚本注入当前 NiceGUI 页面。

    已挂载 ``/resource`` 时通过 ``<script src>`` 引用实际文件，否则把脚本内容
    内联进页面。脚本不存在、为空或注入失败时记录日志并返回 ``False``，编辑器
    会据此禁用主题切换按钮而不影响其它功能。

    Returns:
        bool: 主题脚本是否成功注入。
    """
    try:
        from nicegui import ui
    except Exception as exc:  # noqa: BLE001
        logger.warning("无法导入 NiceGUI，主题脚本未加载：%s", exc)
        return False

    root_path = Path(root)
    path = local_theme_script_path(root_path)
    try:
        if not path.is_file():
            logger.warning("主题脚本不存在：%s", path)
            return False
        content = path.read_text(encoding="utf-8-sig")
        if not content.strip():
            logger.warning("主题脚本为空：%s", path)
            return False
        if _is_static_ready(root_path):
            version = path.stat().st_mtime_ns
            ui.add_head_html(
                f'<script src="{STATIC_URL_PREFIX}/{THEME_SCRIPT_RELATIVE}?v={version}"></script>'
            )
        else:
            safe_content = content.replace("</script", "<\\/script")
            ui.add_head_html(f"<script>{safe_content}</script>")
        ui.add_head_html(_THEME_SYNC_SCRIPT)
        return True
    except Exception as exc:  # noqa: BLE001 —— 主题脚本失败不能拖垮页面
        logger.warning("主题脚本加载失败 %s：%s", path, exc)
        return False
